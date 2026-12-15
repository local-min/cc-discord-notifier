import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { afterEach, beforeEach, test } from "node:test";

import worker, { runSchedule } from "../src/index.js";

const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });

const ENV = {
  TARGET_REPOSITORY: "local-min/cc-discord-notifier",
  DISPATCH_REF: "main",
  WORKFLOWS: "notify.yml, articles.yml",
  GITHUB_APP_ID: "123456",
  GITHUB_APP_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
};
const SCHEDULED = Date.UTC(2026, 11, 15, 1, 15);
const SCHEDULED_ISO = "2026-12-15T01:15:00.000Z";

const json = (status, body) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

// トークン発行の 2 回の後は、ワークフロー名ごとに用意した応答を返す fetch
function fakeGitHub(dispatchStatus) {
  const dispatched = [];
  const impl = async (url, init) => {
    if (url.endsWith("/installation")) return json(200, { id: 7 });
    if (url.endsWith("/access_tokens")) return json(201, { token: "ghs_test" });
    const workflow = url.match(/workflows\/([^/]+)\/dispatches$/)[1];
    dispatched.push({ workflow, body: JSON.parse(init.body) });
    const status = dispatchStatus[workflow] ?? 200;
    return status === 200
      ? json(200, { workflow_run_id: dispatched.length, run_url: "u", html_url: `https://github.com/run/${dispatched.length}` })
      : json(status, { message: "boom" });
  };
  return { impl, dispatched };
}

let logs;
let originalLog;
beforeEach(() => {
  logs = [];
  originalLog = console.log;
  console.log = (line) => logs.push(JSON.parse(line));
});
afterEach(() => {
  console.log = originalLog;
});

test("全ワークフローを予定時刻つきで main に起動し、結果をログに残す", async () => {
  const { impl, dispatched } = fakeGitHub({});
  const results = await runSchedule(ENV, SCHEDULED, { fetchImpl: impl, now: SCHEDULED });

  assert.deepEqual(
    dispatched.map((d) => d.workflow).sort(),
    ["articles.yml", "notify.yml"],
  );
  for (const d of dispatched) {
    assert.deepEqual(d.body, { ref: "main", inputs: { scheduled_at: SCHEDULED_ISO } });
  }
  assert.equal(results.length, 2);
  assert.ok(results.every((r) => r.ok && r.run_id && r.scheduled_at === SCHEDULED_ISO));
  assert.deepEqual(logs, results);
});

test("片方の起動が失敗しても、もう片方は起動し、最後に失敗として返す", async () => {
  const { impl, dispatched } = fakeGitHub({ "notify.yml": 500 });

  await assert.rejects(
    runSchedule(ENV, SCHEDULED, { fetchImpl: impl, now: SCHEDULED }),
    /1\/2 件の起動に失敗: notify\.yml/,
  );
  assert.deepEqual(dispatched.map((d) => d.workflow).sort(), ["articles.yml", "notify.yml"]);
  const byWorkflow = Object.fromEntries(logs.map((l) => [l.workflow, l]));
  assert.equal(byWorkflow["articles.yml"].ok, true);
  assert.equal(byWorkflow["notify.yml"].ok, false);
  assert.match(byWorkflow["notify.yml"].error, /500/);
});

test("設定が欠けていれば GitHub を呼ばずに失敗する", async () => {
  const { impl, dispatched } = fakeGitHub({});
  await assert.rejects(
    runSchedule({ ...ENV, GITHUB_APP_PRIVATE_KEY: "" }, SCHEDULED, { fetchImpl: impl }),
    /GITHUB_APP_PRIVATE_KEY が設定されていない/,
  );
  await assert.rejects(
    runSchedule({ ...ENV, WORKFLOWS: " , " }, SCHEDULED, { fetchImpl: impl }),
    /WORKFLOWS/,
  );
  assert.equal(dispatched.length, 0);
});

test("scheduled ハンドラはトークン発行の失敗をログに残して例外を投げ直す", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => json(404, { message: "Not Found" });
  try {
    await assert.rejects(
      worker.scheduled({ scheduledTime: SCHEDULED, cron: "*/15 * * * *" }, ENV),
      /404/,
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
  assert.equal(logs.length, 1);
  assert.equal(logs[0].ok, false);
  assert.equal(logs[0].scheduled_at, SCHEDULED_ISO);
});
