// GitHub App として認証し、workflow_dispatch を送るための最小限のクライアント。

const API = "https://api.github.com";
const USER_AGENT = "cc-discord-notifier-scheduler";

const encoder = new TextEncoder();

// ---- 秘密鍵の読み込み -------------------------------------------------------
// GitHub App の秘密鍵は PKCS#1（BEGIN RSA PRIVATE KEY）で配布されるが、WebCrypto は
// PKCS#8 しか読めない。PKCS#1 のときは PKCS#8 の入れ物に包んでから読み込む。

function pemToDer(pem) {
  const match = pem.match(/-----BEGIN ([A-Z ]+)-----([\s\S]+?)-----END \1-----/);
  if (!match) {
    throw new Error("秘密鍵を PEM として解釈できない");
  }
  const binary = atob(match[2].replace(/\s+/g, ""));
  const der = Uint8Array.from(binary, (c) => c.charCodeAt(0));
  return { label: match[1], der };
}

function derLength(length) {
  if (length < 0x80) {
    return Uint8Array.of(length);
  }
  const bytes = [];
  for (let n = length; n > 0; n >>= 8) {
    bytes.unshift(n & 0xff);
  }
  return Uint8Array.of(0x80 | bytes.length, ...bytes);
}

function derTlv(tag, content) {
  const length = derLength(content.length);
  const out = new Uint8Array(1 + length.length + content.length);
  out[0] = tag;
  out.set(length, 1);
  out.set(content, 1 + length.length);
  return out;
}

function concat(...parts) {
  const out = new Uint8Array(parts.reduce((sum, p) => sum + p.length, 0));
  let offset = 0;
  for (const p of parts) {
    out.set(p, offset);
    offset += p.length;
  }
  return out;
}

// PrivateKeyInfo ::= SEQUENCE { version INTEGER 0, algorithm AlgorithmIdentifier(rsaEncryption), privateKey OCTET STRING }
const PKCS8_VERSION = Uint8Array.of(0x02, 0x01, 0x00);
const RSA_ALGORITHM = Uint8Array.of(
  0x30, 0x0d, 0x06, 0x09, 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01, 0x05, 0x00,
);

export function pkcs1ToPkcs8(pkcs1) {
  return derTlv(0x30, concat(PKCS8_VERSION, RSA_ALGORITHM, derTlv(0x04, pkcs1)));
}

export async function importAppKey(pem) {
  const { label, der } = pemToDer(pem);
  let pkcs8;
  if (label === "RSA PRIVATE KEY") {
    pkcs8 = pkcs1ToPkcs8(der);
  } else if (label === "PRIVATE KEY") {
    pkcs8 = der;
  } else {
    throw new Error(`対応していない鍵の形式: ${label}`);
  }
  return crypto.subtle.importKey(
    "pkcs8",
    pkcs8,
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["sign"],
  );
}

// ---- JWT --------------------------------------------------------------------

export function base64url(input) {
  const bytes = typeof input === "string" ? encoder.encode(input) : new Uint8Array(input);
  let binary = "";
  for (const b of bytes) {
    binary += String.fromCharCode(b);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// GitHub App の JWT。時計のずれに備えて iat を 60 秒戻し、有効期限は上限（10 分）より短くする。
// iss は App ID（数字）なら数値で、Client ID（Iv で始まる文字列）ならそのまま渡す。
export async function createAppJwt(appId, key, nowSeconds) {
  const issuer = /^\d+$/.test(String(appId)) ? Number(appId) : appId;
  const header = base64url(JSON.stringify({ alg: "RS256", typ: "JWT" }));
  const payload = base64url(
    JSON.stringify({ iat: nowSeconds - 60, exp: nowSeconds + 540, iss: issuer }),
  );
  const signingInput = `${header}.${payload}`;
  const signature = await crypto.subtle.sign(
    "RSASSA-PKCS1-v1_5",
    key,
    encoder.encode(signingInput),
  );
  return `${signingInput}.${base64url(signature)}`;
}

// ---- REST API ---------------------------------------------------------------

async function githubRequest(fetchImpl, method, path, token, body) {
  const response = await fetchImpl(`${API}${path}`, {
    method,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": USER_AGENT,
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const detail = (await response.text()).slice(0, 300);
    throw new Error(`GitHub API ${method} ${path} が ${response.status} を返した: ${detail}`);
  }
  if (response.status === 204) {
    return null;
  }
  return response.json();
}

function splitRepository(repository) {
  const [owner, name, ...rest] = repository.split("/");
  if (!owner || !name || rest.length > 0) {
    throw new Error(`リポジトリは owner/name の形で指定する: ${repository}`);
  }
  return { owner, name };
}

// 対象リポジトリに限定し、Actions の書き込みだけを持つインストールトークン（1 時間で失効）を発行する。
export async function getInstallationToken({ appId, privateKey, repository, fetchImpl, now }) {
  const { owner, name } = splitRepository(repository);
  const key = await importAppKey(privateKey);
  const jwt = await createAppJwt(appId, key, Math.floor(now / 1000));
  const installation = await githubRequest(
    fetchImpl,
    "GET",
    `/repos/${owner}/${name}/installation`,
    jwt,
  );
  const created = await githubRequest(
    fetchImpl,
    "POST",
    `/app/installations/${installation.id}/access_tokens`,
    jwt,
    { repositories: [name], permissions: { actions: "write" } },
  );
  return created.token;
}

// workflow_dispatch を送る。現行 API は run ID を含む 200 を返すが、204 の場合も成功とする。
export async function dispatchWorkflow({ token, repository, workflow, ref, inputs, fetchImpl }) {
  const { owner, name } = splitRepository(repository);
  const result = await githubRequest(
    fetchImpl,
    "POST",
    `/repos/${owner}/${name}/actions/workflows/${encodeURIComponent(workflow)}/dispatches`,
    token,
    { ref, inputs },
  );
  return {
    runId: result?.workflow_run_id ?? null,
    htmlUrl: result?.html_url ?? null,
  };
}
