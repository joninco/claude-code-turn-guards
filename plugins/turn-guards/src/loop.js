/*
 * Pure bounded loop detector for one stream channel.
 *
 * The detector owns the text of exactly one visible-text block, one thinking
 * block, or one tool-input id. It keeps a bounded suffix of that text and
 * reports the earliest eligible hit in original UTF-16 coordinates. It has no
 * I/O, no timers, and no dependency on the host or on provider vocabulary.
 */

const MAX_RETAINED = 32768;
const SEGMENT_LOOKBACK = 16384;
const LOW_DIVERSITY_WINDOW = 250;
const LOW_DIVERSITY_LOOKBACK = 4096;

const MIN_UNIT = 2;
const MAX_UNIT = 60;
const MIN_COPIES = 4;
const MIN_REPEAT = 180;

const LETTER_OR_EMOJI = /[\p{L}\p{Extended_Pictographic}]/u;
const LETTER = /\p{L}/u;
const DIGIT = /\d/u;
const SPACE = /\s/u;
const LINE_BREAK = /[\n\r\u2028\u2029]/u;

const SIGNATURE_PRIORITY = Object.freeze({
  "replacement-glyph": 0,
  "micro-frame": 1,
  verbatim: 2,
  "short-intent": 3,
  "intent-thrash": 4,
  "whitespace-repeat": 5,
  "near-duplicate": 6,
  "low-diversity": 7,
  "low-novelty": 8,
  "tool-input": 0,
});

/*
 * Syntactic English clause starts used to find fused intent frames. These are
 * pronouns, auxiliaries, and sequence words, not provider or model phrases.
 */
const INTENT_MOUTH = new RegExp(
  "\\b(?:" +
    [
      "let\\s+me",
      "i\\s+will",
      "i['\\u2019]ll",
      "i\\s+need\\s+to",
      "i\\s+should",
      "i\\s+am\\s+going\\s+to",
      "i['\\u2019]m\\s+going\\s+to",
      "we\\s+will",
      "we['\\u2019]ll",
      "we\\s+need\\s+to",
      "we\\s+should",
      "let['\\u2019]s",
      "now",
      "then",
      "next",
      "first",
      "second",
      "third",
      "finally",
      "okay",
      "ok",
    ].join("|") +
    ")\\b",
  "gi",
);

const CONTENT_STOPWORDS = new Set([
  "a",
  "an",
  "and",
  "are",
  "as",
  "at",
  "be",
  "been",
  "being",
  "but",
  "by",
  "can",
  "could",
  "do",
  "does",
  "doing",
  "for",
  "from",
  "had",
  "has",
  "have",
  "he",
  "her",
  "here",
  "him",
  "his",
  "how",
  "i",
  "if",
  "in",
  "into",
  "is",
  "it",
  "its",
  "just",
  "let",
  "me",
  "more",
  "most",
  "my",
  "need",
  "no",
  "not",
  "now",
  "of",
  "on",
  "or",
  "our",
  "out",
  "she",
  "should",
  "so",
  "some",
  "than",
  "that",
  "the",
  "their",
  "them",
  "then",
  "there",
  "these",
  "they",
  "this",
  "those",
  "to",
  "too",
  "up",
  "us",
  "was",
  "we",
  "were",
  "what",
  "when",
  "where",
  "which",
  "who",
  "why",
  "will",
  "with",
  "would",
  "you",
  "your",
]);

const URL_RE = /(?:https?:\/\/|www\.)/i;
const INLINE_CODE_RE = /`[^`]*`/;
const PATH_RE =
  /(?:^|[\s([{<'"`=:,;])(?:[A-Za-z]:[\\/]|~[\\/]|\.{1,2}[\\/]|[\\/])[^\s]+/;
const EXTENSION_RE =
  /\b[A-Za-z0-9_-]+\.(?:js|mjs|cjs|ts|tsx|jsx|py|json|jsonl|md|txt|sh|bash|zsh|yaml|yml|toml|rs|go|java|c|h|cc|cpp|hpp|html|css|scss|sql|xml|ini|cfg|conf|log|vue|rb|php|pl|lua|kt|swift|lock)\b/i;
const IDENTIFIER_RE =
  /\b(?:[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+|[a-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*|[A-Z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*)\b/;
const NUMBER_RE = /\d+/u;
const ANCHOR_PATTERNS = [
  INLINE_CODE_RE,
  URL_RE,
  PATH_RE,
  EXTENSION_RE,
  IDENTIFIER_RE,
  NUMBER_RE,
];

function isObject(value) {
  return value !== null && typeof value === "object";
}

function hasLetterOrEmoji(text) {
  for (let index = 0; index < text.length; index += 1) {
    const code = text.charCodeAt(index);
    if ((code >= 0x41 && code <= 0x5a) || (code >= 0x61 && code <= 0x7a)) {
      return true;
    }
    if (code >= 0x80) return LETTER_OR_EMOJI.test(text);
  }
  return false;
}

function hasWordLetter(text) {
  for (let index = 0; index < text.length; index += 1) {
    const code = text.charCodeAt(index);
    if ((code >= 0x41 && code <= 0x5a) || (code >= 0x61 && code <= 0x7a)) {
      return true;
    }
    if (code >= 0x80) return LETTER.test(text);
  }
  return false;
}

function hasDigit(text) {
  return DIGIT.test(text);
}

function isWhitespaceChar(ch) {
  return ch !== undefined && SPACE.test(ch);
}

function hasLineBreak(text) {
  return LINE_BREAK.test(text);
}

function tokenAround(text, start, end) {
  const isBoundary = (ch) => ch === undefined || /[\s()[\]{}<>,;'"`]/u.test(ch);
  let left = start;
  let right = end;
  while (left > 0 && !isBoundary(text[left - 1])) left -= 1;
  while (right < text.length && !isBoundary(text[right])) right += 1;
  return text.slice(left, right).replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "");
}

function anchorSignature(text) {
  for (const pattern of ANCHOR_PATTERNS) {
    pattern.lastIndex = 0;
    const match = pattern.exec(text);
    if (match === null) continue;
    if (pattern === INLINE_CODE_RE) return match[0];
    return tokenAround(text, match.index, match.index + match[0].length);
  }
  return null;
}

function normalizeWords(text) {
  let value = text;
  try {
    value = value.normalize("NFKC");
  } catch (error) {
    // A lone surrogate remains usable as text; normalization is only a
    // comparison convenience, so continue with the original string.
  }
  value = value.toLowerCase();
  value = value
    .replace(/['\u2019]ll\b/gu, " will")
    .replace(/['\u2019]re\b/gu, " are")
    .replace(/['\u2019]ve\b/gu, " have")
    .replace(/['\u2019]m\b/gu, " am")
    .replace(/n['\u2019]t\b/gu, " not");
  value = value.replace(/[^\p{L}\p{N}\s]+/gu, " ");
  value = value.replace(/\s+/gu, " ").trim();
  return value;
}

function wordArray(normalized) {
  return normalized.length === 0 ? [] : normalized.split(" ");
}

function trigramSet(normalized) {
  const set = new Set();
  for (let index = 0; index + 3 <= normalized.length; index += 1) {
    set.add(normalized.slice(index, index + 3));
  }
  return set;
}

function jaccard(left, right) {
  if (left.size === 0 || right.size === 0) return 0;
  let intersection = 0;
  const smaller = left.size <= right.size ? left : right;
  const larger = left.size <= right.size ? right : left;
  for (const value of smaller) {
    if (larger.has(value)) intersection += 1;
  }
  const union = left.size + right.size - intersection;
  return union === 0 ? 0 : intersection / union;
}




function protectedAt(intervals, index) {
  let low = 0;
  let high = intervals.length - 1;
  while (low <= high) {
    const middle = (low + high) >> 1;
    const [start, end] = intervals[middle];
    if (index < start) high = middle - 1;
    else if (index >= end) low = middle + 1;
    else return true;
  }
  return false;
}


/*
 * A repeated table or box-drawing row is structured layout, not prose
 * repetition. The gate applies only after a candidate already meets the
 * verbatim thresholds, so ordinary prose pays no cost for it.
 */
function looksStructuredUnit(unit) {
  const lines = unit
    .split(/\r\n|\r|\n|\u2028|\u2029/u)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
  if (lines.length === 0) return false;
  if (lines.length >= 2 && /[|\u2502]/u.test(unit)) return true;
  let structured = 0;
  for (const line of lines) {
    if (
      /^[|+]/.test(line) ||
      /[|\u2502]\s*$/u.test(line) ||
      (line.match(/[|\u2502]/gu) || []).length >= 2
    ) {
      structured += 1;
      continue;
    }
    if (/^[-=*_#]{3,}$/u.test(line)) {
      structured += 1;
      continue;
    }
    const symbols = (line.match(/[^\p{L}\p{N}\s]/gu) || []).length;
    if (symbols / line.length > 0.35) structured += 1;
  }
  if (structured === lines.length) return true;
  const symbols = (unit.match(/[^\p{L}\p{N}\s]/gu) || []).length;
  return lines.length >= 2 && symbols / unit.length > 0.35;
}

function isStructuredSegment(text) {
  const trimmed = text.trim();
  if (trimmed.length === 0) return true;
  return (
    /^[|+]/u.test(trimmed) ||
    (trimmed.match(/[|\u2502]/gu) || []).length >= 2 ||
    /^[-=*_#]{3,}$/u.test(trimmed) ||
    /^[\s|+\-=_#{}\u2500-\u257f]+$/u.test(trimmed)
  );
}

function findVerbatimRun(text, floor, structuredGate = true) {
  const startFloor = Math.max(0, floor);
  const lastStart = text.length - MIN_UNIT * MIN_COPIES;
  for (let start = startFloor; start <= lastStart; start += 1) {
    const first = text[start];
    let match = text.indexOf(first, start + MIN_UNIT);
    while (match !== -1 && match - start <= MAX_UNIT) {
      const width = match - start;
      if (start + width * MIN_COPIES <= text.length) {
        const secondMatches =
          width < 2 ||
          start + width + 1 >= text.length ||
          text.charCodeAt(start + 1) === text.charCodeAt(start + width + 1);
        if (secondMatches) {
          const unit = text.slice(start, start + width);
          if (hasLetterOrEmoji(unit)) {
            let copies = 1;
            let position = start + width;
            while (
              position + width <= text.length &&
              text.startsWith(unit, position)
            ) {
              copies += 1;
              position += width;
            }
            if (copies >= MIN_COPIES && copies * width >= MIN_REPEAT) {
              if (!structuredGate || !looksStructuredUnit(unit)) {
                const needed = Math.max(MIN_COPIES, Math.ceil(MIN_REPEAT / width));
                return {
                  start,
                  unit,
                  eligibleAt: start + needed * width,
                };
              }
            }
          }
        }
      }
      match = text.indexOf(first, match + 1);
    }
  }
  return null;
}

function lowDiversityEligibility(text, lineStart, end) {
  const first = lineStart + LOW_DIVERSITY_WINDOW;
  if (first > end) return end;
  for (let position = first; position <= end; position += 1) {
    const window = text.slice(position - LOW_DIVERSITY_WINDOW, position);
    const distinct = new Set();
    let whitespace = 0;
    for (const ch of window) {
      distinct.add(ch);
      if (SPACE.test(ch)) whitespace += 1;
    }
    if (
      distinct.size <= 10 &&
      whitespace / LOW_DIVERSITY_WINDOW <= 0.9
    ) {
      return position;
    }
  }
  return end;
}

function detectLowDiversity(text, protectedIntervals) {
  let end = text.length;
  while (end > 0 && isWhitespaceChar(text[end - 1])) end -= 1;
  if (end < LOW_DIVERSITY_WINDOW) return null;

  let lineStart = end;
  while (lineStart > 0 && !LINE_BREAK.test(text[lineStart - 1])) lineStart -= 1;
  let runStart = lineStart;
  while (runStart < end && (text[runStart] === " " || text[runStart] === "\t")) {
    runStart += 1;
  }
  if (end - runStart < LOW_DIVERSITY_WINDOW) return null;

  const windowStart = Math.max(runStart, end - LOW_DIVERSITY_WINDOW);
  const tail = text.slice(windowStart, end);
  if (hasLineBreak(tail)) return null;

  const distinct = new Set();
  let whitespace = 0;
  for (const ch of tail) {
    distinct.add(ch);
    if (SPACE.test(ch)) whitespace += 1;
  }
  if (distinct.size > 10) return null;
  if (whitespace / tail.length > 0.9) return null;

  let start = end;
  const floor = Math.max(runStart, end - LOW_DIVERSITY_LOOKBACK);
  const counts = new Map();
  let typeCount = 0;
  for (let index = end - 1; index >= floor; index -= 1) {
    const ch = text[index];
    const next = (counts.get(ch) || 0) + 1;
    counts.set(ch, next);
    if (next === 1) typeCount += 1;
    if (typeCount > 10) break;
    start = index;
  }
  if (end - start < LOW_DIVERSITY_WINDOW) return null;

  /*
   * If a long low-diversity token follows a whitespace boundary, the prose
   * before that boundary is not part of the degenerate region. The token
   * still has to be saturated on its own.
   */
  let lastSpace = end - 1;
  while (lastSpace >= lineStart && !isWhitespaceChar(text[lastSpace])) lastSpace -= 1;
  if (lastSpace >= lineStart) {
    const token = text.slice(lastSpace + 1, end);
    const tokenLength = token.length;
    if (!hasLineBreak(token)) {
      const tokenTypes = new Set();
      for (const ch of token) tokenTypes.add(ch);
      const longToken = tokenLength >= LOW_DIVERSITY_WINDOW;
      const glyphSuffix =
        tokenLength >= MIN_REPEAT &&
        tokenTypes.size <= 2 &&
        hasWordLetter(text.slice(lineStart, lastSpace));
      if (tokenTypes.size <= 10 && (longToken || glyphSuffix)) {
        start = lastSpace + 1;
      }
    }
  }

  if (protectedAt(protectedIntervals, start)) return null;
  return {
    start,
    eligibleAt: lowDiversityEligibility(text, lineStart, end),
  };
}

function prepareNearSegments(segments, offset, protectedIntervals) {
  return segments.map((segment) => ({
    segment,
    normalized: segment.nearNormalized,
    length: segment.nearLength,
    trigrams: segment.nearTrigrams,
    protected:
      segment.protected === true ||
      protectedAt(protectedIntervals, offset + segment.start),
  }));
}

function markNearMatches(prepared) {
  const matched = new Array(prepared.length).fill(false);
  for (let index = 0; index < prepared.length; index += 1) {
    const current = prepared[index];
    if (current.protected || current.length < 60 || current.trigrams === null) continue;
    const first = Math.max(0, index - 15);
    const last = Math.min(prepared.length, index + 16);
    for (let other = first; other < last; other += 1) {
      if (other === index) continue;
      const candidate = prepared[other];
      if (candidate.protected || candidate.length < 60 || candidate.trigrams === null) {
        continue;
      }
      if (jaccard(current.trigrams, candidate.trigrams) >= 0.8) {
        matched[index] = true;
        break;
      }
    }
  }
  return matched;
}

function nearClusterCandidates(prepared, matched) {
  const candidates = [];
  const warmupEnd = prepared.length >= 8 ? prepared[7].segment.end : 0;
  for (let index = 0; index < prepared.length; index += 1) {
    if (!matched[index]) continue;
    let count = 0;
    const limit = Math.min(prepared.length, index + 8);
    for (let other = index; other < limit; other += 1) {
      if (!matched[other]) continue;
      count += 1;
      if (count === 4) {
        candidates.push({
          start: prepared[index].segment.start,
          eligibleAt: Math.max(warmupEnd, prepared[other].segment.end),
        });
        break;
      }
    }
  }
  return candidates;
}

function nearDuplicateSegments(segments, offset, protectedIntervals) {
  if (segments.length < 8) return null;
  /*
   * Scan the whole bounded segment history and choose the cluster whose
   * fourth match completes earliest. A long loop therefore reports its first
   * threshold crossing rather than the trailing window, and an old cluster
   * that already crossed the threshold keeps its original boundary.
   */
  const all = prepareNearSegments(segments, offset, protectedIntervals);
  const allMatched = markNearMatches(all);
  const candidates = nearClusterCandidates(all, allMatched);
  if (candidates.length === 0) return null;
  let best = candidates[0];
  for (const candidate of candidates.slice(1)) {
    if (candidate.eligibleAt < best.eligibleAt) {
      best = candidate;
    } else if (
      candidate.eligibleAt === best.eligibleAt &&
      candidate.start < best.start
    ) {
      best = candidate;
    }
  }
  return best;
}

function prepareLowNoveltySegments(segments, offset, protectedIntervals) {
  return segments.map((segment) => ({
    segment,
    normalized: segment.normalized,
    length: segment.length,
    letter: segment.letter,
    protected:
      segment.protected === true ||
      protectedAt(protectedIntervals, offset + segment.start),
    anchor: segment.anchor,
    bigrams: segment.bigrams,
  }));
}

function lowNoveltyWindow(window) {
  const anchors = new Set();
  let totalBigrams = 0;
  for (const item of window) {
    if (item.protected || item.length < 12 || !item.letter) return false;
    if (item.anchor !== null) anchors.add(item.anchor);
    if (anchors.size > 1) return false;
    totalBigrams += item.bigrams.size;
  }
  if (totalBigrams < 24) return false;

  const bigramCounts = new Map();
  for (const item of window) {
    for (const bigram of item.bigrams) {
      bigramCounts.set(bigram, (bigramCounts.get(bigram) || 0) + 1);
    }
  }
  let repeatedBigrams = 0;
  for (const count of bigramCounts.values()) {
    if (count >= 3) repeatedBigrams += 1;
  }
  if (repeatedBigrams === 0) return false;
  if (bigramCounts.size / totalBigrams > 0.6) return false;

  /*
   * Short intent frames can also have low lexical novelty. Leave the more
   * specific short-intent signature to report that shape instead of latching
   * low-novelty one segment before short-intent becomes eligible.
   */
  const shortFrames = window.every((item) => {
    const length = item.length;
    return length >= 12 && length <= 59 && item.letter;
  });
  if (shortFrames) {
    const prefix = intentPrefix(window[0].normalized);
    if (
      prefix !== null &&
      window.every((item) => intentPrefix(item.normalized) === prefix)
    ) {
      return false;
    }
  }
  return true;
}

function lowNoveltySegments(segments, offset, protectedIntervals) {
  if (segments.length < 8) return null;
  const prepared = prepareLowNoveltySegments(segments, offset, protectedIntervals);

  /*
   * The first crossing occurs at the oldest eight-segment window that
   * qualifies. Scanning forward from the retained start keeps a long run's
   * boundary at the beginning and preserves an older window that already
   * crossed the threshold before the current tail.
   */
  for (let start = 0; start + 8 <= prepared.length; start += 1) {
    if (lowNoveltyWindow(prepared.slice(start, start + 8))) {
      return {
        start: prepared[start].segment.start,
        eligibleAt: prepared[start + 7].segment.end,
      };
    }
  }
  return null;
}

const INTENT_START =
  /^(?:let me|let us|let s|i will|i need|i should|i must|i can|i want|i am going|we will|we need|we should|we must|we can|we want|now (?:i|we|let)|then (?:i|we|let)|next (?:i|we|let)|first (?:i|we|let)|okay|ok|sure)\b/u;

/*
 * A short-intent frame must begin with an action or intent construction.
 * Merely sharing the first two words of descriptive prose is not enough.
 */
function intentPrefix(normalized) {
  const match = INTENT_START.exec(normalized);
  return match === null ? null : match[0];
}

function shortIntentSegments(segments, offset, protectedIntervals) {
  const prepared = segments.map((segment) => ({
    segment,
    normalized: segment.normalized,
    valid:
      !segment.protected &&
      !protectedAt(protectedIntervals, offset + segment.start) &&
      segment.length >= 12 &&
      segment.length <= 59 &&
      segment.letter,
    prefix: segment.intent,
    anchor: segment.anchor,
  }));

  /*
   * A hit first occurs when nine contiguous frames sharing one intent prefix
   * exist. Starting the scan at the oldest segment keeps the reported boundary
   * at the beginning of a long run instead of the beginning of its final
   * twelve-frame window.
   */
  for (let start = 0; start < prepared.length; start += 1) {
    if (!prepared[start].valid || prepared[start].prefix === null) continue;
    const prefix = prepared[start].prefix;
    const phrasings = new Set();
    const anchors = new Set();
    let end = start;
    while (end < prepared.length && end - start < 12) {
      const item = prepared[end];
      if (!item.valid || item.prefix !== prefix) break;
      phrasings.add(item.normalized);
      if (item.anchor !== null) anchors.add(item.anchor);
      end += 1;
    }
    if (end - start >= 9 && phrasings.size <= 12 && anchors.size <= 2) {
      return {
        start: prepared[start].segment.start,
        eligibleAt: prepared[start + 8].segment.end,
      };
    }
  }
  return null;
}

function microWindowStart(run) {
  if (run.length < 10) return null;
  const window = run.slice(-16);
  const counts = new Map();
  for (const item of window) {
    counts.set(item.normalized, (counts.get(item.normalized) || 0) + 1);
  }
  let repeated = 0;
  for (const count of counts.values()) {
    if (count > 1) repeated += count;
  }
  if (counts.size > 8 || repeated * 2 < window.length) return null;

  const allCounts = new Map();
  for (const item of run) {
    allCounts.set(item.normalized, (allCounts.get(item.normalized) || 0) + 1);
  }
  let firstRepeated = 0;
  while (
    firstRepeated < run.length &&
    allCounts.get(run[firstRepeated].normalized) === 1
  ) {
    firstRepeated += 1;
  }
  const suffixPhrases = new Set(
    run.slice(firstRepeated).map((item) => item.normalized),
  );
  /*
   * A single phrase repeated with whitespace is a verbatim or
   * whitespace-repeat shape, not a recycle of distinct micro-frames.
   * Leave that shape to those families so the first hit does not depend
   * on which threshold the current chunk happens to cross.
   */
  if (firstRepeated >= run.length || suffixPhrases.size <= 1) return null;
  return {
    start: run[firstRepeated].segment.start,
    eligibleAt: run[run.length - 1].segment.end,
  };
}

function microFrameSegments(segments, offset, protectedIntervals) {
  let run = [];
  for (const segment of segments) {
    const qualifies =
      !segment.protected &&
      !protectedAt(protectedIntervals, offset + segment.start) &&
      segment.length >= 2 &&
      segment.length <= 14 &&
      segment.letter &&
      !segment.digit &&
      segment.anchor === null;
    if (!qualifies) {
      run = [];
      continue;
    }
    run.push({ segment, normalized: segment.normalized });
    const candidate = microWindowStart(run);
    if (candidate !== null) return candidate;
  }
  return null;
}

function contentBigrams(normalized) {
  const words = wordArray(normalized);
  const bigrams = new Set();
  for (let index = 0; index + 1 < words.length; index += 1) {
    if (
      CONTENT_STOPWORDS.has(words[index]) &&
      CONTENT_STOPWORDS.has(words[index + 1])
    ) {
      continue;
    }
    bigrams.add(words[index] + " " + words[index + 1]);
  }
  return bigrams;
}

function intentThrashFrames(text, windowStartRelative, windowEnd, offset, protectedIntervals) {
  const windowText = text.slice(windowStartRelative, windowEnd);
  const starts = [];
  INTENT_MOUTH.lastIndex = 0;
  let match;
  while ((match = INTENT_MOUTH.exec(windowText)) !== null) {
    starts.push(match.index);
    if (match.index === INTENT_MOUTH.lastIndex) INTENT_MOUTH.lastIndex += 1;
  }

  const frames = [];
  for (let index = 0; index < starts.length; index += 1) {
    const start = starts[index];
    const end = index + 1 < starts.length ? starts[index + 1] : windowText.length;
    let left = start;
    let right = end;
    while (left < right && isWhitespaceChar(windowText[left])) left += 1;
    while (right > left && isWhitespaceChar(windowText[right - 1])) right -= 1;
    if (right <= left) continue;
    const frameText = windowText.slice(left, right);
    /*
     * This signature describes fused narration, not a list of sentences.
     * A sentence terminator or line break between intent mouths means the
     * other frame detectors can classify the text, and intent-thrash abstains.
     */
    if (/[.!?\n\r\u2028\u2029]/u.test(frameText)) continue;
    const normalized = normalizeWords(frameText);
    if (normalized.length < 4 || !hasWordLetter(normalized)) continue;
    if (protectedAt(protectedIntervals, offset + windowStartRelative + left)) continue;
    frames.push({
      start: windowStartRelative + left,
      end: windowStartRelative + right,
      normalized,
      anchors: anchorSignature(frameText),
    });
  }
  return frames;
}

function intentThrashInFrames(frames, text) {
  for (let start = 0; start < frames.length; start += 1) {
    const counts = new Map();
    const anchors = new Set();
    const limit = Math.min(frames.length, start + 16);
    for (let end = start; end < limit; end += 1) {
      const frame = frames[end];
      for (const bigram of contentBigrams(frame.normalized)) {
        counts.set(bigram, (counts.get(bigram) || 0) + 1);
      }
      if (frame.anchors !== null) anchors.add(frame.anchors);
      if (anchors.size > 1) break;
      if (frame.end - frames[start].start > 1000) break;
      if (end - start < 5) continue;
      const runText = text
        .slice(frames[start].start, frame.end)
        .replace(/[.!?]+$/u, "");
      if (/[.!?\n\r\u2028\u2029]/u.test(runText)) break;
      let repeated = false;
      for (const count of counts.values()) {
        if (count >= 3) {
          repeated = true;
          break;
        }
      }
      if (repeated) {
        return { start: frames[start].start, eligibleAt: frame.end };
      }
    }
  }
  return null;
}

function intentThrashSegments(text, offset, protectedIntervals) {
  if (text.length < 20) return null;
  /*
   * Scan the retained history for the earliest fused run whose qualifying
   * span is at most 1000 characters. Using the whole retained window keeps
   * the offset stable when a long run grows past the trailing 1000 chars.
   */
  const frames = intentThrashFrames(text, 0, text.length, offset, protectedIntervals);
  if (frames.length < 6) return null;
  return intentThrashInFrames(frames, text);
}


function createLoopDetector(options) {
  const settings = isObject(options) ? options : {};
  const channel =
    typeof settings.channel === "string" && settings.channel.length > 0
      ? settings.channel
      : "visible";
  const allowRepetition = settings.allowRepetition === true;
  const tool = channel.startsWith("tool:");

  const MAX_SEGMENTS = 512;
  const MAX_SEGMENT_TEXT = 1024;
  const STATE_SLACK = 4096;

  let chars = [];
  let flags = [];
  let fullLineFlags = [];
  let base = 0;
  let hit = null;

  let lineStartAbs = 0;
  let fenceOpen = false;
  let fenceDelimiter = "";
  let fenceRunLength = 0;
  let lineFullProtected = false;
  let lineFullMarked = false;
  let lineLeading = true;
  let linePrefix = "";
  let lineFenceCandidate = false;
  let lineFenceDelimiter = "";
  let lineFenceRunLength = 0;
  let lineFenceRunComplete = false;
  let lineFenceTrailingWhitespace = true;
  let inlineDelimiterLength = 0;
  let inlinePendingRun = 0;
  let lineQuoteOpen = false;
  let pendingCrLf = false;
  let pendingCrLfProtected = false;
  let pendingCrLfFull = false;

  const rawRunStart = new Int32Array(MAX_UNIT + 1).fill(-1);
  const rawLastEnd = new Int32Array(MAX_UNIT + 1).fill(-1);
  let collapsedChars = [];
  let collapsedRaw = [];
  const colRunStart = new Int32Array(MAX_UNIT + 1).fill(-1);
  const colLastRel = new Int32Array(MAX_UNIT + 1).fill(-1);
  let previousWhitespace = true;

  let lowChars = [];
  let lowCounts = new Map();
  let lowWhitespace = 0;
  let lowNewlines = 0;

  let replacementIndices = [];

  let segments = [];
  let segmentChars = [];
  let segmentStartAbs = 0;
  let segmentLength = 0;
  let segmentLastChar = "";

  let mouthTail = "";
  let lastMouthEnd = -1;

  function absoluteEnd() {
    return base + chars.length;
  }

  function relativeIndex(abs) {
    return abs - base;
  }

  function tailText(count) {
    const size = Math.min(chars.length, count);
    return chars.slice(chars.length - size).join("");
  }

  function blocksEqual(rel, width) {
    const left = rel - 2 * width + 1;
    const right = rel - width + 1;
    for (let offset = 0; offset < width; offset += 1) {
      if (chars[left + offset] !== chars[right + offset]) return false;
    }
    return true;
  }

  function unitAt(startAbs, width) {
    const start = relativeIndex(startAbs);
    if (start < 0 || start + width > chars.length) return null;
    return chars.slice(start, start + width).join("");
  }

  function isFullLineProtected(abs) {
    if (tool) return false;
    if (abs < base) return true;
    const rel = relativeIndex(abs);
    if (rel < 0 || rel >= chars.length) return true;
    return fullLineFlags[rel] === 1;
  }

  function isProtected(abs) {
    if (tool) return false;
    if (abs < base) return true;
    const rel = relativeIndex(abs);
    if (rel < 0 || rel >= chars.length) return true;
    return flags[rel] === 1;
  }

  function clearOpenSegment() {
    segmentChars = [];
    segmentStartAbs = 0;
    segmentLength = 0;
    segmentLastChar = "";
  }

  function breakDetectionRuns() {
    rawRunStart.fill(-1);
    rawLastEnd.fill(-1);
    collapsedChars = [];
    collapsedRaw = [];
    colRunStart.fill(-1);
    colLastRel.fill(-1);
    previousWhitespace = true;
    lowChars = [];
    lowCounts = new Map();
    lowWhitespace = 0;
    lowNewlines = 0;
    replacementIndices = [];
    mouthTail = "";
    lastMouthEnd = -1;
    clearOpenSegment();
  }

  function isTranscriptPrefix(text) {
    return /^(?:user|assistant|human|ai|you|model|system|q|a)\s*:/iu.test(text);
  }

  function isLineBreakChar(ch) {
    return (
      ch === "\n" ||
      ch === "\r" ||
      ch === "\u2028" ||
      ch === "\u2029"
    );
  }

  function resetInlineState() {
    inlineDelimiterLength = 0;
    inlinePendingRun = 0;
  }

  function resetLineFenceState() {
    lineFenceCandidate = false;
    lineFenceDelimiter = "";
    lineFenceRunLength = 0;
    lineFenceRunComplete = false;
    lineFenceTrailingWhitespace = true;
  }

  /*
   * A backtick run is a delimiter only after its length is known. While the
   * run is pending, all of its code units are protected. A run closes an
   * open span only when its length exactly matches the opening delimiter.
   */
  function finishInlineRun() {
    if (inlinePendingRun === 0) return;
    if (inlineDelimiterLength === 0) {
      inlineDelimiterLength = inlinePendingRun;
    } else if (inlinePendingRun === inlineDelimiterLength) {
      inlineDelimiterLength = 0;
    }
    inlinePendingRun = 0;
  }

  function beginLine(absAfterBreak) {
    lineStartAbs = absAfterBreak;
    lineFullProtected = fenceOpen;
    lineFullMarked = false;
    lineLeading = true;
    linePrefix = "";
    resetLineFenceState();
  }

  function markFullLine(abs) {
    const rel = relativeIndex(abs);
    if (rel < 0 || rel >= chars.length) return;
    if (!lineFullMarked) {
      const from = Math.max(base, lineStartAbs - 1);
      for (let index = from; index <= abs; index += 1) {
        const indexRel = relativeIndex(index);
        if (indexRel >= 0 && indexRel < flags.length) {
          flags[indexRel] = 1;
          fullLineFlags[indexRel] = 1;
        }
      }
      lineFullMarked = true;
    } else {
      flags[rel] = 1;
      fullLineFlags[rel] = 1;
    }
  }

  /*
   * Track the delimiter and complete opening-run length for a possible fence
   * line. The line prefix is capped for blockquote and transcript tests, but
   * the fence run itself is counted without a storage cap.
   */
  function updateLineFence(ch) {
    if (lineLeading) {
      if (ch === " " || ch === "\t") return;
      lineLeading = false;
      linePrefix = ch;
      if (
        inlineDelimiterLength === 0 &&
        inlinePendingRun === 0 &&
        (ch === "`" || ch === "~")
      ) {
        lineFenceCandidate = true;
        lineFenceDelimiter = ch;
        lineFenceRunLength = 1;
        lineFenceRunComplete = false;
        lineFenceTrailingWhitespace = true;
      }
      return;
    }

    if (linePrefix.length < 24) linePrefix += ch;
    if (!lineFenceCandidate) return;

    if (!lineFenceRunComplete) {
      if (ch === lineFenceDelimiter) {
        lineFenceRunLength += 1;
        return;
      }
      lineFenceRunComplete = true;
      if (ch !== " " && ch !== "\t") lineFenceTrailingWhitespace = false;
      return;
    }
    if (ch !== " " && ch !== "\t") lineFenceTrailingWhitespace = false;
  }

  function lineOpensFence() {
    return (
      !fenceOpen &&
      lineFenceCandidate &&
      lineFenceRunLength >= 3
    );
  }

  function lineClosesFence() {
    return (
      fenceOpen &&
      lineFenceCandidate &&
      lineFenceDelimiter === fenceDelimiter &&
      lineFenceRunLength >= fenceRunLength &&
      lineFenceTrailingWhitespace
    );
  }

  function startsMidToken(abs) {
    if (abs <= base) return false;
    const current = chars[relativeIndex(abs)];
    const previous = chars[relativeIndex(abs - 1)];
    return (
      current !== undefined &&
      previous !== undefined &&
      /[\p{L}\p{N}_]/u.test(current) &&
      /[\p{L}\p{N}_]/u.test(previous)
    );
  }

  function processProtectionChar(ch, abs) {
    if (tool) return;
    const rel = relativeIndex(abs);
    if (rel < 0 || rel >= chars.length) return;

    /*
     * CRLF is one line ending. The CR side has already classified and reset
     * the line; the following LF shares that protection decision.
     */
    if (pendingCrLf) {
      pendingCrLf = false;
      if (ch === "\n") {
        if (pendingCrLfFull) {
          flags[rel] = 1;
          fullLineFlags[rel] = 1;
        } else if (pendingCrLfProtected) {
          flags[rel] = 1;
        }
        pendingCrLfProtected = false;
        pendingCrLfFull = false;
        beginLine(abs + 1);
        return;
      }
      pendingCrLfProtected = false;
      pendingCrLfFull = false;
    }

    if (isLineBreakChar(ch)) {
      const wasFull = lineFullProtected || fenceOpen;
      const inlineActive =
        inlineDelimiterLength > 0 || inlinePendingRun > 0;
      finishInlineRun();

      const closing = lineClosesFence();
      const opening = !closing && lineOpensFence();
      const breakFull = wasFull || opening;
      const breakProtected = breakFull || inlineActive || lineQuoteOpen;

      if (breakFull) {
        flags[rel] = 1;
        fullLineFlags[rel] = 1;
      } else if (breakProtected) {
        flags[rel] = 1;
      }

      /*
       * A quotation that crosses a line break is quoted material, not one
       * continued assistant segment. Drop prior segment evidence so the
       * text before and after the quotation cannot form one fabricated run.
       */
      if (lineQuoteOpen) segments = [];

      if (closing) {
        fenceOpen = false;
        fenceDelimiter = "";
        fenceRunLength = 0;
        resetInlineState();
        resetDetectionState();
      } else if (opening) {
        fenceOpen = true;
        fenceDelimiter = lineFenceDelimiter;
        fenceRunLength = lineFenceRunLength;
        resetInlineState();
        resetDetectionState();
      }

      beginLine(abs + 1);
      if (ch === "\r") {
        pendingCrLf = true;
        pendingCrLfProtected = breakProtected;
        pendingCrLfFull = breakFull;
      }
      return;
    }

    updateLineFence(ch);

    const wasFull = lineFullProtected;
    if (
      fenceOpen ||
      (lineFenceCandidate && !fenceOpen && lineFenceRunLength >= 3) ||
      linePrefix.startsWith(">") ||
      isTranscriptPrefix(linePrefix)
    ) {
      lineFullProtected = true;
    }

    if (lineFullProtected) {
      if (!wasFull) resetInlineState();
      markFullLine(abs);
      return;
    }

    if (ch === "`") {
      inlinePendingRun += 1;
      flags[rel] = 1;
      return;
    }

    finishInlineRun();
    const inlineProtected = inlineDelimiterLength > 0;
    let marked = inlineProtected;

    if (!inlineProtected && (ch === '"' || ch === "\u201c" || ch === "\u201d")) {
      if (ch === "\u201d") {
        if (lineQuoteOpen) lineQuoteOpen = false;
      } else if (ch === "\u201c") {
        lineQuoteOpen = true;
      } else {
        lineQuoteOpen = !lineQuoteOpen;
      }
      marked = true;
    } else if (!inlineProtected && lineQuoteOpen) {
      marked = true;
    }
    if (marked) flags[rel] = 1;
  }

  function resetDetectionState() {
    rawRunStart.fill(-1);
    rawLastEnd.fill(-1);
    collapsedChars = [];
    collapsedRaw = [];
    colRunStart.fill(-1);
    colLastRel.fill(-1);
    previousWhitespace = true;
    lowChars = [];
    lowCounts = new Map();
    lowWhitespace = 0;
    lowNewlines = 0;
    replacementIndices = [];
    segments = [];
    clearOpenSegment();
    mouthTail = "";
    lastMouthEnd = -1;
  }

  function reset() {
    chars = [];
    flags = [];
    fullLineFlags = [];
    base = 0;
    hit = null;
    lineStartAbs = 0;
    fenceOpen = false;
    fenceDelimiter = "";
    fenceRunLength = 0;
    lineFullProtected = false;
    lineFullMarked = false;
    lineLeading = true;
    linePrefix = "";
    resetLineFenceState();
    resetInlineState();
    lineQuoteOpen = false;
    pendingCrLf = false;
    pendingCrLfProtected = false;
    pendingCrLfFull = false;
    resetDetectionState();
  }

  function commit(candidates) {
    if (candidates.length === 0) return;
    let best = null;
    let bestEligible = 0;
    for (const candidate of candidates) {
      if (!Number.isInteger(candidate.start) || candidate.start < 0) continue;
      const eligibleAt = Number.isFinite(candidate.eligibleAt)
        ? candidate.eligibleAt
        : absoluteEnd();
      if (best === null) {
        best = candidate;
        bestEligible = eligibleAt;
        continue;
      }
      if (eligibleAt < bestEligible) {
        best = candidate;
        bestEligible = eligibleAt;
        continue;
      }
      if (eligibleAt > bestEligible) continue;
      if (candidate.start < best.start) {
        best = candidate;
        continue;
      }
      if (candidate.start === best.start) {
        const left = SIGNATURE_PRIORITY[candidate.signature] ?? 99;
        const right = SIGNATURE_PRIORITY[best.signature] ?? 99;
        if (left < right) best = candidate;
      }
    }
    if (best === null) return;
    const result = { signature: best.signature, trimAt: best.start };
    if (typeof best.unit === "string") result.unit = best.unit;
    hit = result;
  }

  function processVerbatim(abs) {
    const rel = chars.length - 1;
    const end = abs + 1;
    const candidates = [];
    for (let width = MIN_UNIT; width <= MAX_UNIT; width += 1) {
      if (rel + 1 < width * 2) continue;
      if (chars[rel] !== chars[rel - width]) {
        rawRunStart[width] = -1;
        rawLastEnd[width] = -1;
        continue;
      }
      if (width > 1 && chars[rel - 1] !== chars[rel - width - 1]) {
        rawRunStart[width] = -1;
        rawLastEnd[width] = -1;
        continue;
      }
      if (!blocksEqual(rel, width)) {
        rawRunStart[width] = -1;
        rawLastEnd[width] = -1;
        continue;
      }
      let startAbs = rawRunStart[width];
      if (startAbs < 0 || rawLastEnd[width] !== abs) {
        startAbs = end - 2 * width;
      }
      rawRunStart[width] = startAbs;
      rawLastEnd[width] = end;
      const span = end - startAbs;
      if (span % width !== 0 || span < MIN_REPEAT) continue;
      const copies = span / width;
      if (copies < MIN_COPIES) continue;
      let unit = chars.slice(rel - width + 1, rel + 1).join("");
      if (!hasLetterOrEmoji(unit)) continue;
      if (!tool && looksStructuredUnit(unit)) continue;
      if (startAbs > 0 && /^[\s.!?,;:]+/u.test(unit)) {
        const word = /[\p{L}\p{Extended_Pictographic}]/u.exec(unit);
        if (word !== null && word.index > 0) {
          const shiftedStart = startAbs + word.index;
          const shiftedSpan = end - shiftedStart;
          const shiftedCopies = Math.floor(shiftedSpan / width);
          if (
            shiftedCopies < MIN_COPIES ||
            shiftedCopies * width < MIN_REPEAT
          ) {
            continue;
          }
          startAbs = shiftedStart;
          unit = unitAt(startAbs, width) || unit;
        }
      }
      if (startsMidToken(startAbs)) continue;
      if (isProtected(startAbs)) continue;
      candidates.push({
        signature: tool ? "tool-input" : "verbatim",
        start: startAbs,
        unit,
        eligibleAt: end,
      });
    }
    return candidates;
  }

  function processCollapsedChar(collapsedChar, rawAbs) {
    collapsedChars.push(collapsedChar);
    collapsedRaw.push(rawAbs);
    if (collapsedChars.length > 1024) {
      collapsedChars.splice(0, 512);
      collapsedRaw.splice(0, 512);
    }
    const rel = collapsedChars.length - 1;
    const end = rawAbs + 1;
    const candidates = [];
    for (let width = MIN_UNIT; width <= MAX_UNIT; width += 1) {
      if (rel + 1 < width * 2) continue;
      if (collapsedChars[rel] !== collapsedChars[rel - width]) {
        colRunStart[width] = -1;
        colLastRel[width] = -1;
        continue;
      }
      if (width > 1 && collapsedChars[rel - 1] !== collapsedChars[rel - width - 1]) {
        colRunStart[width] = -1;
        colLastRel[width] = -1;
        continue;
      }
      let equal = true;
      for (let offset = 0; offset < width; offset += 1) {
        if (
          collapsedChars[rel - 2 * width + 1 + offset] !==
          collapsedChars[rel - width + 1 + offset]
        ) {
          equal = false;
          break;
        }
      }
      if (!equal) {
        colRunStart[width] = -1;
        colLastRel[width] = -1;
        continue;
      }
      let startRel = colRunStart[width];
      if (startRel < 0 || colLastRel[width] !== rel - 1) {
        startRel = rel + 1 - 2 * width;
      }
      colRunStart[width] = startRel;
      colLastRel[width] = rel;
      if (startRel < 0) continue;
      const span = rel + 1 - startRel;
      if (span % width !== 0 || span < MIN_REPEAT) continue;
      const copies = span / width;
      if (copies < MIN_COPIES) continue;
      let unit = collapsedChars.slice(rel - width + 1, rel + 1).join("");
      if (!hasLetterOrEmoji(unit)) continue;
      if (!tool && looksStructuredUnit(unit)) continue;
      if (/^[\s.!?,;:]+/u.test(unit)) {
        const word = /[\p{L}\p{Extended_Pictographic}]/u.exec(unit);
        if (word !== null && word.index > 0) {
          const shiftedRel = startRel + word.index;
          const shiftedSpan = rel + 1 - shiftedRel;
          const shiftedCopies = Math.floor(shiftedSpan / width);
          if (
            shiftedCopies < MIN_COPIES ||
            shiftedCopies * width < MIN_REPEAT
          ) {
            continue;
          }
          startRel = shiftedRel;
          unit = collapsedChars.slice(startRel, startRel + width).join("");
        }
      }
      if (startRel < 0 || startRel >= collapsedRaw.length) continue;
      const startRaw = collapsedRaw[startRel];
      if (startsMidToken(startRaw)) continue;
      if (isProtected(startRaw)) continue;
      if (!tool) {
        const rawTail = tailText(1024);
        const rawBase = absoluteEnd() - rawTail.length;
        const rawRun = findVerbatimRun(rawTail, 0, true);
        if (
          rawRun !== null &&
          rawBase + rawRun.start <= startRaw
        ) {
          continue;
        }
      }
      candidates.push({
        signature: tool ? "tool-input" : "whitespace-repeat",
        start: startRaw,
        unit,
        eligibleAt: end,
      });
    }
    return candidates;
  }

  function processWhitespace(ch, abs) {
    const whitespace = isWhitespaceChar(ch);
    if (whitespace) {
      if (!previousWhitespace) {
        previousWhitespace = true;
        return processCollapsedChar(" ", abs);
      }
      previousWhitespace = true;
      return [];
    }
    previousWhitespace = false;
    return processCollapsedChar(ch, abs);
  }

  function processLowDiversity(ch, abs) {
    lowChars.push(ch);
    lowCounts.set(ch, (lowCounts.get(ch) || 0) + 1);
    if (SPACE.test(ch)) lowWhitespace += 1;
    if (LINE_BREAK.test(ch)) lowNewlines += 1;
    if (lowChars.length > LOW_DIVERSITY_WINDOW) {
      const removed = lowChars.shift();
      const count = (lowCounts.get(removed) || 1) - 1;
      if (count === 0) lowCounts.delete(removed);
      else lowCounts.set(removed, count);
      if (SPACE.test(removed)) lowWhitespace -= 1;
      if (LINE_BREAK.test(removed)) lowNewlines -= 1;
    }
    if (lowChars.length < LOW_DIVERSITY_WINDOW) return [];
    if (abs + 1 - lineStartAbs < LOW_DIVERSITY_WINDOW) return [];
    if (lowCounts.size > 10) return [];
    if (lowWhitespace / LOW_DIVERSITY_WINDOW > 0.9) return [];
    if (lowNewlines > 0) return [];

    const tail = tailText(4096);
    const tailBase = absoluteEnd() - tail.length;
    const lineStartRel = Math.max(0, lineStartAbs - tailBase);
    const result = detectLowDiversity(tail, []);
    if (result === null) return [];
    const startAbs = tailBase + result.start;
    if (isProtected(startAbs)) return [];
    return [
      {
        signature: tool ? "tool-input" : "low-diversity",
        start: startAbs,
        eligibleAt: abs + 1,
      },
    ];
  }

  function processReplacement(ch, abs) {
    if (ch === "\uFFFD") replacementIndices.push(abs);
    if (replacementIndices.length > 64) replacementIndices.shift();
    while (
      replacementIndices.length > 0 &&
      replacementIndices[0] < abs - 199
    ) {
      replacementIndices.shift();
    }
    if (replacementIndices.length < 10) return [];
    const candidates = [];
    for (let index = 0; index + 9 < replacementIndices.length; index += 1) {
      const last = replacementIndices[index + 9];
      if (last < abs + 1 - 100) continue;
      if (last - replacementIndices[index] < 100) {
        candidates.push({
          signature: tool ? "tool-input" : "replacement-glyph",
          start: replacementIndices[index],
          eligibleAt: abs + 1,
        });
        break;
      }
    }
    return candidates;
  }

  function completeSegment(endAbs, text, terminated) {
    const startAbs = segmentStartAbs;
    clearOpenSegment();
    if (text.length === 0) return [];
    const fullProtected = isFullLineProtected(startAbs);
    const protectedSegment = isProtected(startAbs);
    if (fullProtected) {
      segments = [];
      return [];
    }
    if (protectedSegment || isStructuredSegment(text)) {
      return [];
    }
    const storedText =
      text.length > MAX_SEGMENT_TEXT ? text.slice(0, MAX_SEGMENT_TEXT) : text;
    const normalized = normalizeWords(storedText);
    const nearNormalized = normalized.slice(0, 700);
    const words = wordArray(normalized);
    const bigrams = new Set();
    for (let index = 0; index + 1 < words.length; index += 1) {
      bigrams.add(words[index] + " " + words[index + 1]);
    }
    segments.push({
      start: startAbs,
      end: endAbs,
      text: storedText,
      normalized,
      length: normalized.length,
      letter: hasWordLetter(normalized),
      digit: hasDigit(normalized),
      anchor: anchorSignature(storedText),
      intent: intentPrefix(normalized),
      bigrams,
      nearNormalized,
      nearLength: nearNormalized.length,
      nearTrigrams: nearNormalized.length >= 3 ? trigramSet(nearNormalized) : null,
      protected: false,
      terminated,
    });
    let total = 0;
    for (const segment of segments) total += segment.text.length;
    while (
      segments.length > MAX_SEGMENTS ||
      (total > SEGMENT_LOOKBACK && segments.length > 1)
    ) {
      total -= segments[0].text.length;
      segments.shift();
    }
    if (tool) {
      const near = nearDuplicateSegments(segments, 0, []);
      return near === null
        ? []
        : [
            {
              signature: "tool-input",
              start: near.start,
              eligibleAt: near.eligibleAt,
            },
          ];
    }
    const candidates = [];
    const near = nearDuplicateSegments(segments, 0, []);
    if (near !== null) {
      candidates.push({
        signature: "near-duplicate",
        start: near.start,
        eligibleAt: near.eligibleAt,
      });
    }
    const novelty = lowNoveltySegments(segments, 0, []);
    if (novelty !== null) {
      candidates.push({
        signature: "low-novelty",
        start: novelty.start,
        eligibleAt: novelty.eligibleAt,
      });
    }
    const shortIntent = shortIntentSegments(segments, 0, []);
    if (shortIntent !== null) {
      candidates.push({
        signature: "short-intent",
        start: shortIntent.start,
        eligibleAt: shortIntent.eligibleAt,
      });
    }
    const micro = microFrameSegments(segments, 0, []);
    if (micro !== null) {
      candidates.push({
        signature: "micro-frame",
        start: micro.start,
        eligibleAt: micro.eligibleAt,
      });
    }
    return candidates;
  }

  function appendSegmentChar(ch) {
    segmentLength += 1;
    segmentLastChar = ch;
    /*
     * Segment detectors use at most the first 1,024 code units. Keeping only
     * that prefix bounds an unfinished line without changing their input.
     */
    if (segmentChars.length < MAX_SEGMENT_TEXT) segmentChars.push(ch);
  }

  function processSegmentChar(ch, abs) {
    if (ch === "\n" || ch === "\r" || ch === "\u2028" || ch === "\u2029") {
      if (segmentLength === 0) return [];
      return completeSegment(abs, segmentChars.join(""), true);
    }
    if (isWhitespaceChar(ch)) {
      if (segmentLength === 0) return [];
      /*
       * A period, exclamation, or question mark closes a segment only when
       * the next code unit is whitespace. Deferring that decision until the
       * lookahead arrives keeps decimals, initials written without a space,
       * and joined text on one delivery-independent timeline.
       */
      if (
        segmentLastChar === "." ||
        segmentLastChar === "!" ||
        segmentLastChar === "?"
      ) {
        return completeSegment(abs, segmentChars.join(""), true);
      }
      appendSegmentChar(ch);
      return [];
    }
    if (segmentLength === 0) segmentStartAbs = abs;
    appendSegmentChar(ch);
    return [];
  }

  function processMouth(ch, abs) {
    mouthTail += ch;
    if (mouthTail.length > 64) mouthTail = mouthTail.slice(-64);
    INTENT_MOUTH.lastIndex = 0;
    let matchedEnd = false;
    let match;
    while ((match = INTENT_MOUTH.exec(mouthTail)) !== null) {
      if (match.index + match[0].length === mouthTail.length) {
        matchedEnd = true;
        break;
      }
      if (match.index === INTENT_MOUTH.lastIndex) INTENT_MOUTH.lastIndex += 1;
    }
    if (!matchedEnd || abs + 1 <= lastMouthEnd) return [];
    lastMouthEnd = abs + 1;
    if (isProtected(abs)) return [];

    const size = Math.min(chars.length, 1000);
    const tail = chars.slice(chars.length - size).join("");
    const tailBase = abs + 1 - size;
    const intervals = [];
    let open = -1;
    for (let index = 0; index < tail.length; index += 1) {
      const protectedChar = isProtected(tailBase + index);
      if (protectedChar && open < 0) open = index;
      else if (!protectedChar && open >= 0) {
        intervals.push([open, index]);
        open = -1;
      }
    }
    if (open >= 0) intervals.push([open, tail.length]);
    const result = intentThrashSegments(tail, 0, intervals);
    if (result === null) return [];
    return [
      {
        signature: "intent-thrash",
        start: tailBase + result.start,
        eligibleAt: abs + 1,
      },
    ];
  }

  function push(delta) {
    if (hit !== null) return hit;
    if (typeof delta !== "string") {
      throw new TypeError("push() expects a string");
    }
    if (delta.length === 0) return null;
    if (allowRepetition) {
      for (let index = 0; index < delta.length; index += 1) {
        chars.push(delta[index]);
        flags.push(0);
        fullLineFlags.push(0);
        if (chars.length > MAX_RETAINED + STATE_SLACK) trimState(false);
      }
      trimState(delta.length > 1);
      return null;
    }

    for (let index = 0; index < delta.length && hit === null; index += 1) {
      const ch = delta[index];
      chars.push(ch);
      flags.push(0);
      fullLineFlags.push(0);
      if (chars.length > MAX_RETAINED + STATE_SLACK) trimState(false);
      const abs = base + chars.length - 1;
      processProtectionChar(ch, abs);
      const rel = relativeIndex(abs);
      if (!tool && flags[rel] === 1) {
        if (fullLineFlags[rel] === 1) segments = [];
        breakDetectionRuns();
        continue;
      }

      const candidates = [];
      candidates.push(...processVerbatim(abs));
      candidates.push(...processWhitespace(ch, abs));
      candidates.push(...processLowDiversity(ch, abs));
      candidates.push(...processReplacement(ch, abs));
      candidates.push(...processSegmentChar(ch, abs));
      candidates.push(...processMouth(ch, abs));
      commit(candidates);
    }

    /*
     * Punctuation at the end of a push is not yet a sentence boundary: the
     * next push may continue a decimal, an initial, or a joined token. The
     * segment closes when the following code unit supplies the same
     * lookahead a whole-push delivery sees.
     */
    trimState(hit !== null || delta.length > 1);
    return hit;
  }

  function trimState(exact) {
    const keep = exact ? MAX_RETAINED : MAX_RETAINED + STATE_SLACK;
    if (chars.length > keep) {
      const remove = chars.length - MAX_RETAINED;
      chars.splice(0, remove);
      flags.splice(0, remove);
      fullLineFlags.splice(0, remove);
      base += remove;
    }
  }

  return {
    push,
    reset,
    get retainedLength() {
      return chars.length;
    },
  };
}

export { createLoopDetector };
