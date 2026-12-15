import assert from "node:assert/strict";
import { generateKeyPairSync, verify } from "node:crypto";
import { test } from "node:test";

import {
  base64url,
  createAppJwt,
  dispatchWorkflow,
  getInstallationToken,
  importAppKey,
} from "../src/github.js";

const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
const PKCS1_PEM = privateKey.export({ type: "pkcs1", format: "pem" });
const PKCS8_PEM = privateKey.export({ type: "pkcs8", format: "pem" });

function decodeSegment(segment) {
  return JSON.parse(Buffer.from(segment, "base64url").toString("utf8"));
}

function assertValidJwt(jwt, { iss, now }) {
  const [header, payload, signature] = jwt.split(".");
  assert.deepEqual(decodeSegment(header), { alg: "RS256", typ: "JWT" });
  assert.deepEqual(decodeSegment(payload), { iat: now - 60, exp: now + 540, iss });
  const ok = verify(
    "sha256",
    Buffer.from(`${header}.${payload}`),
    publicKey,
    Buffer.from(signature, "base64url"),
  );
  assert.ok(ok, "公開鍵で署名を検証できること");
}

// 呼び出しを記録し、用意した応答を順に返す fetch
function fakeFetch(responses) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, method: init.method, headers: init.headers, body: init.body && JSON.parse(init.body) });
    const next = responses.shift();
    if (!next) {
      throw new Error(`想定外の呼び出し: ${init.method} ${url}`);
    }
    return typeof next === "function" ? next(url, init) : next;
  };
  return { impl, calls };
}

const json = (status, body) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

test("base64url はパディングなしの URL 安全な文字で符号化する", () => {
  assert.equal(base64url(Uint8Array.of(0xfb, 0xff, 0xfe)), "-__-");
  assert.equal(base64url("ab"), "YWI");
});

for (const [name, pem] of [
  ["PKCS#1", PKCS1_PEM],
  ["PKCS#8", PKCS8_PEM],
]) {
  test(`${name} の秘密鍵で署名した JWT を公開鍵で検証できる`, async () => {
    const key = await importAppKey(pem);
    const jwt = await createAppJwt("Iv23test", key, 1_700_000_000);
    assertValidJwt(jwt, { iss: "Iv23test", now: 1_700_000_000 });
  });
}

test("App ID は数値の iss にする", async () => {
  const key = await importAppKey(PKCS1_PEM);
  assertValidJwt(await createAppJwt("123456", key, 1_700_000_000), { iss: 123456, now: 1_700_000_000 });
});

test("PEM でない秘密鍵は分かるエラーにする", async () => {
  await assert.rejects(importAppKey("not a key"), /PEM として解釈できない/);
});

test("インストールトークンは対象リポジトリと Actions 書き込みに限定して発行する", async () => {
  const { impl, calls } = fakeFetch([json(200, { id: 42 }), json(201, { token: "ghs_test" })]);
  const token = await getInstallationToken({
    appId: "123456",
    privateKey: PKCS1_PEM,
    repository: "local-min/cc-discord-notifier",
    fetchImpl: impl,
    now: 1_700_000_000_500,
  });

  assert.equal(token, "ghs_test");
  assert.equal(calls[0].method, "GET");
  assert.equal(calls[0].url, "https://api.github.com/repos/local-min/cc-discord-notifier/installation");
  assert.equal(calls[1].method, "POST");
  assert.equal(calls[1].url, "https://api.github.com/app/installations/42/access_tokens");
  assert.deepEqual(calls[1].body, {
    repositories: ["cc-discord-notifier"],
    permissions: { actions: "write" },
  });
  for (const call of calls) {
    const jwt = call.headers.Authorization.replace(/^Bearer /, "");
    assertValidJwt(jwt, { iss: 123456, now: 1_700_000_000 });
  }
});

test("dispatch は 200 の run ID を返し、204 も成功として扱う", async () => {
  const { impl, calls } = fakeFetch([
    json(200, { workflow_run_id: 123, run_url: "https://api.github.com/x", html_url: "https://github.com/x" }),
    new Response(null, { status: 204 }),
  ]);
  const args = {
    token: "ghs_test",
    repository: "local-min/cc-discord-notifier",
    ref: "main",
    inputs: { scheduled_at: "2026-12-15T00:00:00.000Z" },
    fetchImpl: impl,
  };

  assert.deepEqual(await dispatchWorkflow({ ...args, workflow: "notify.yml" }), {
    runId: 123,
    htmlUrl: "https://github.com/x",
  });
  assert.deepEqual(await dispatchWorkflow({ ...args, workflow: "articles.yml" }), {
    runId: null,
    htmlUrl: null,
  });
  assert.equal(
    calls[0].url,
    "https://api.github.com/repos/local-min/cc-discord-notifier/actions/workflows/notify.yml/dispatches",
  );
  assert.equal(calls[0].headers.Authorization, "Bearer ghs_test");
  assert.deepEqual(calls[0].body, { ref: "main", inputs: { scheduled_at: "2026-12-15T00:00:00.000Z" } });
});

test("dispatch の失敗は状態コードと本文を含むエラーにする", async () => {
  const { impl } = fakeFetch([json(422, { message: "Unexpected inputs provided" })]);
  await assert.rejects(
    dispatchWorkflow({
      token: "ghs_test",
      repository: "local-min/cc-discord-notifier",
      workflow: "notify.yml",
      ref: "main",
      inputs: {},
      fetchImpl: impl,
    }),
    /422.*Unexpected inputs provided/,
  );
});

test("owner/name 形式でないリポジトリは拒否する", async () => {
  const { impl } = fakeFetch([]);
  await assert.rejects(
    dispatchWorkflow({ token: "t", repository: "cc-discord-notifier", workflow: "a.yml", ref: "main", inputs: {}, fetchImpl: impl }),
    /owner\/name/,
  );
});
