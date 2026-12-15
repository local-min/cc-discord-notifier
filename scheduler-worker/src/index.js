// Cron Trigger で 15 分ごとに起動し、通知ワークフローを workflow_dispatch で起動する。
// GitHub の schedule イベントは遅延・欠落が多いため（#6）、起動だけをこの Worker が担う。
// 通知処理・state 管理・二重投稿の防止は、これまでどおり各ワークフローが行う。

import { dispatchWorkflow, getInstallationToken } from "./github.js";

function log(record) {
  console.log(JSON.stringify(record));
}

function parseWorkflows(value) {
  const workflows = (value ?? "")
    .split(",")
    .map((w) => w.trim())
    .filter(Boolean);
  if (workflows.length === 0) {
    throw new Error("WORKFLOWS に起動するワークフローを 1 つ以上指定する");
  }
  return workflows;
}

function requireEnv(env, name) {
  const value = env[name];
  if (!value) {
    throw new Error(`${name} が設定されていない`);
  }
  return value;
}

export async function runSchedule(env, scheduledTime, { fetchImpl = fetch, now = Date.now() } = {}) {
  const scheduledAt = new Date(scheduledTime).toISOString();
  const repository = requireEnv(env, "TARGET_REPOSITORY");
  const ref = requireEnv(env, "DISPATCH_REF");
  const workflows = parseWorkflows(env.WORKFLOWS);

  const token = await getInstallationToken({
    appId: requireEnv(env, "GITHUB_APP_ID"),
    privateKey: requireEnv(env, "GITHUB_APP_PRIVATE_KEY"),
    repository,
    fetchImpl,
    now,
  });

  // 片方が失敗しても、もう片方は起動する
  const settled = await Promise.allSettled(
    workflows.map((workflow) =>
      dispatchWorkflow({
        token,
        repository,
        workflow,
        ref,
        inputs: { scheduled_at: scheduledAt },
        fetchImpl,
      }),
    ),
  );

  const results = settled.map((outcome, i) => {
    const record = { scheduled_at: scheduledAt, workflow: workflows[i] };
    if (outcome.status === "fulfilled") {
      Object.assign(record, { ok: true, run_id: outcome.value.runId, run_url: outcome.value.htmlUrl });
    } else {
      Object.assign(record, { ok: false, error: String(outcome.reason?.message ?? outcome.reason) });
    }
    log(record);
    return record;
  });

  const failed = results.filter((r) => !r.ok);
  if (failed.length > 0) {
    // 呼び出しを失敗として記録させ、Workers のログで見つけられるようにする
    throw new Error(
      `${failed.length}/${results.length} 件の起動に失敗: ${failed.map((r) => r.workflow).join(", ")}`,
    );
  }
  return results;
}

export default {
  async scheduled(controller, env) {
    try {
      await runSchedule(env, controller.scheduledTime);
    } catch (error) {
      log({ ok: false, scheduled_at: new Date(controller.scheduledTime).toISOString(), error: error.message });
      throw error;
    }
  },
};
