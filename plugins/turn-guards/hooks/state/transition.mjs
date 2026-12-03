#!/usr/bin/env node
/*
 * JSON stdin/stdout boundary for the pure recovery transition.
 *
 * The bridge invokes this file once per lifecycle event with argv and a JSON
 * object {previous,event}. Keeping the policy import here means the Python
 * store never evaluates JavaScript or parses command strings.
 */

import { pathToFileURL, fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const defaultModule = resolve(here, '..', '..', 'src', 'recovery.js');

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return Buffer.concat(chunks).toString('utf8');
}

export async function runTransition(input, modulePath = defaultModule) {
  if (!input || typeof input !== 'object' || Array.isArray(input)) {
    throw new Error('transition input must be an object');
  }
  if (!Object.prototype.hasOwnProperty.call(input, 'event') || !input.event
      || typeof input.event !== 'object' || Array.isArray(input.event)) {
    throw new Error('transition input must contain an event object');
  }
  const module = await import(pathToFileURL(modulePath).href);
  if (typeof module.transition !== 'function') {
    throw new Error(`${modulePath} does not export transition(previous,event)`);
  }
  const result = await module.transition(input.previous ?? null, input.event);
  if (!result || typeof result !== 'object' || !result.state || !result.action) {
    throw new Error('transition did not return {state,action}');
  }
  return { state: result.state, action: result.action };
}

async function main() {
  const text = await readStdin();
  let input;
  try {
    input = JSON.parse(text);
  } catch (error) {
    throw new Error(`invalid JSON input: ${error.message}`);
  }
  const modulePath = process.argv[2] ? resolve(process.argv[2]) : defaultModule;
  const result = await runTransition(input, modulePath);
  process.stdout.write(JSON.stringify(result) + '\n');
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  main().catch((error) => {
    process.stderr.write(String(error?.stack ?? error) + '\n');
    process.exitCode = 1;
  });
}
