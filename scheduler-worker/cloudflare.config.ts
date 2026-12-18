import { bindings, defineConfig, triggers } from "cf/config";

export default defineConfig({
	worker: {
		name: "cc-discord-notifier-scheduler",
		compatibilityDate: "2026-12-01",
		entrypoint: "src/index.js",
		// Cron Trigger だけで動かし、HTTP では公開しない
		workersDev: false,
		previewUrls: false,
		observability: {
			enabled: true,
		},
		triggers: [
			// UTC。notify.yml / articles.yml を 15 分ごとに workflow_dispatch で起動する
			triggers.scheduled({
				schedule: "*/15 * * * *",
			}),
		],
		env: {
			TARGET_REPOSITORY: bindings.text("local-min/cc-discord-notifier"),
			DISPATCH_REF: bindings.text("main"),
			WORKFLOWS: bindings.text("notify.yml,articles.yml"),
			// 値は config に書かず `cf workers secrets update` で登録する
			GITHUB_APP_ID: bindings.secret(),
			GITHUB_APP_PRIVATE_KEY: bindings.secret(),
		},
	},
});
