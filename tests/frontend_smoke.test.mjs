import { test, expect } from "@playwright/test";
import { createReadStream } from "node:fs";
import { stat } from "node:fs/promises";
import { createServer } from "node:http";
import { extname, resolve } from "node:path";
import { configPayload } from "./fixtures/config-payload.mjs";

const ROOT = resolve(import.meta.dirname, "..");
const PAGE_PATH = "/pages/%E4%B8%BB%E5%8A%A8%E5%9B%9E%E5%A4%8D%E8%AE%BE%E7%BD%AE/index.html";
const MIME = {
  ".css": "text/css; charset=utf-8",
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
};

let server;
let baseUrl;

test.beforeAll(async () => {
  server = createServer(async (request, response) => {
    const pathname = decodeURIComponent(new URL(request.url, baseUrl).pathname);
    if (pathname === "/api/plugin/page/bridge-sdk.js") {
      response.writeHead(200, { "Content-Type": MIME[".js"] });
      response.end("");
      return;
    }
    try {
      const path = resolve(ROOT, `.${pathname}`);
      const file = await stat(path);
      if (!file.isFile()) throw new Error("not a file");
      response.writeHead(200, {
        "Content-Type": MIME[extname(path)] || "application/octet-stream",
      });
      createReadStream(path).pipe(response);
    } catch {
      response.writeHead(404).end();
    }
  });
  await new Promise((resolveListen) => server.listen(0, "127.0.0.1", resolveListen));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
});

test.afterAll(async () => {
  await new Promise((resolveClose) => server.close(resolveClose));
});

async function openPage(page, { config, decisionProviders = [{ id: "decision-provider", label: "Decision Model" }] }) {
  await page.addInitScript(
    ({ config, decisionProviders }) => {
      window.__savedConfig = null;
      window.AstrBotPluginPage = {
        ready: async () => true,
        apiGet: async (endpoint) => {
          if (endpoint === "config") return config;
          if (endpoint === "providers")
            return { ok: true, providers: [], decision_providers: decisionProviders };
          if (endpoint === "ui/theme") return { ok: true, theme: "light" };
          return { ok: true };
        },
        apiPost: async (endpoint, body) => {
          if (endpoint === "config") {
            window.__savedConfig = body;
            return {
              ok: true,
              config: { ...config, ...body },
              config_revision: `sha256:${"c".repeat(64)}`,
              runtime_enabled: true,
              adjusted_fields: [],
            };
          }
          return { ok: true, theme: body?.theme || "light" };
        },
      };
    },
    { config, decisionProviders },
  );
  await page.goto(`${baseUrl}${PAGE_PATH}`);
  await expect(page.locator("#boot")).toHaveClass(/is-hidden/);
}

test("decision mode shows its own preview and only saves active fields", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await openPage(page, { config: configPayload() });

  await expect(page.locator("#llmDecisionOptions")).toBeVisible();
  await expect(page.locator("#nativeDecisionOptions")).toBeHidden();
  await expect(page.locator("#promptPreview")).toContainText("输出 JSON");
  await expect(page.locator("#promptPreview")).not.toContainText("Bot名称:");

  await page.locator("#botNameInput").fill(" 小月 ");
  await page.locator("#botNameInput").press("Enter");
  await expect.poll(() => page.evaluate(() => window.__savedConfig)).toBeNull();
  await expect(page.locator("#promptPreview")).toContainText("Bot名称: 小月");

  await page.locator("#decisionBackendInput").selectOption("decision");
  await expect(page.locator("#llmDecisionOptions")).toBeHidden();
  await expect(page.locator("#nativeDecisionOptions")).toBeVisible();
  await expect(page.locator("#decisionApiStatus")).toBeHidden();
  await expect(page.locator("#decisionPromptInput")).toHaveValue(
    "判断规则:\n- 默认保守克制",
  );
  await expect(page.locator("#quoteModeInput option[value='model']")).toHaveText(
    "由判断模型决定",
  );
  await expect(page.locator("#decisionPromptLabel")).toHaveText("判断规则");
  await expect(page.locator("#promptPreview")).toContainText("[自动注入] 判断问题:");
  await expect(page.locator("#promptPreview")).toContainText(
    "Bot 此刻应该主动发送一条简短回复。",
  );
  await expect(page.locator("#promptPreview")).toContainText("[来自编辑框] 判断规则:");
  await expect(page.locator("#promptPreview")).toContainText("[自动读取] 聊天上下文:");
  await expect(page.locator("#promptPreview")).toContainText(
    "会话: aiocqhttp:GroupMessage:demo_group_001",
  );
  await expect(page.locator("#promptPreview")).toContainText(
    "至少 8 条当前会话历史，8 条为下限",
  );
  await page.locator("#minContextInput").fill("12");
  await expect(page.locator("#promptPreview")).toContainText(
    "至少 12 条当前会话历史，8 条为下限",
  );
  await page.locator("#minContextInput").fill("3");
  await expect(page.locator("#promptPreview")).toContainText(
    "至少 8 条当前会话历史，8 条为下限",
  );
  await page.locator("#minContextInput").fill("8");
  await expect(page.locator("#promptPreview")).not.toContainText("should_reply");
  await expect(page.locator("#promptPreview")).not.toContainText("判断规则:\n判断规则:");

  await page.locator("#decisionPromptInput").fill(
    "会话: {session}\nBot名称: {bot_name}\n最近消息:\n{recent_messages}\n\n任务:\n判断是否回复。\n\n判断规则:\n请根据 {latest_message} 判断是否回复。\n- 只接技术问题\n\n输出要求:\n只输出 JSON",
  );
  await expect(page.locator("#promptPreview")).toContainText(
    "请根据 最后一条消息 判断是否回复。",
  );
  await expect(page.locator("#promptPreview")).toContainText("- 只接技术问题");
  await expect(page.locator("#promptPreview")).not.toContainText("任务:");
  await expect(page.locator("#promptPreview")).not.toContainText("输出要求");
  await expect(page.locator("#promptPreview")).not.toContainText(
    "请根据 这个问题有没有更稳一点的做法？",
  );
  const previewText = await page.locator("#promptPreview").innerText();
  expect((previewText.match(/判断规则:/g) || []).length).toBe(1);
  expect((previewText.match(/最近消息/g) || []).length).toBe(1);
  await page.locator("#resetPromptBtn").click();
  await expect(page.locator("#decisionPromptInput")).toHaveValue(
    "判断规则:\n- 默认保守克制",
  );
  await page.locator("#decisionProviderSelect").selectOption("decision-provider");
  await page.locator("#decisionThresholdInput").fill("0.72");
  await page.locator("#saveTopBtn").click();

  await expect.poll(() => page.evaluate(() => window.__savedConfig)).toMatchObject({
    decision_backend: "decision",
    decision_provider_id: "decision-provider",
    decision_threshold: 0.72,
    bot_name: "小月",
  });
  await expect.poll(() => page.evaluate(() => window.__savedConfig)).not.toHaveProperty(
    "decision_temperature",
  );
  await expect(page.locator("#toast")).toHaveText("配置已保存");

  await page.locator("#decisionBackendInput").selectOption("llm");
  await expect(page.locator("#decisionApiStatus")).toBeHidden();
  await page.locator("#saveTopBtn").click();
  await expect.poll(() => page.evaluate(() => window.__savedConfig)).toMatchObject({
    decision_backend: "llm",
  });
  await expect.poll(() => page.evaluate(() => window.__savedConfig)).not.toHaveProperty(
    "decision_threshold",
  );

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
    390,
  );
});

test("navigation, tablet anchors, and dependent controls stay in sync", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await openPage(page, {
    config: configPayload({ whitelist_sessions: [], bot_aliases: ["小月", "月月"] }),
  });

  await expect(page.locator("#promptPreview")).toContainText("Bot名称: 小月、月月");
  await expect(page.locator("#whitelistSummary")).toContainText("不会主动回复任何会话");
  await expect(page.locator('.sidenav-link[data-target="selfStat"]')).toHaveClass(/is-current/);

  await page.locator("#sec-runtime summary").click();
  const inheritRow = page.locator("#sec-runtime label.toggle-row").filter({
    hasText: "允许继承插件工具",
  });
  await expect(page.locator("#proactivePreserveToolSchemaInput")).toBeDisabled();
  await inheritRow.click();
  await expect(page.locator("#proactivePreserveToolSchemaInput")).toBeEnabled();
  await inheritRow.click();
  await expect(page.locator("#proactivePreserveToolSchemaInput")).toBeDisabled();

  await page.locator('.sidenav-link[data-target="sec-triggers"]').click();
  await expect(page.locator('.sidenav-link[data-target="sec-triggers"]')).toHaveClass(
    /is-current/,
  );
  await page.locator('.sidenav-link[data-target="sec-vision"]').click();
  await expect(page.locator('.sidenav-link[data-target="sec-vision"]')).toHaveClass(
    /is-current/,
  );

  await page.setViewportSize({ width: 768, height: 900 });
  await page.locator('.sidenav-link[data-target="sec-model"]').click();
  await expect(page.locator("#navSaveState")).toBeVisible();
  await expect
    .poll(() =>
      page.evaluate(() => {
        const nav = document.querySelector(".sidenav").getBoundingClientRect();
        const target = document.getElementById("sec-model").getBoundingClientRect();
        return Math.round(target.top - nav.bottom);
      }),
    )
    .toBeGreaterThanOrEqual(8);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(
    768,
  );
});

test("unsupported host warns and blocks entering decision mode", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await openPage(page, {
    config: configPayload({ decision_backend: "decision", decision_api_available: false }),
  });

  await expect(page.locator("#nativeDecisionOptions")).toBeVisible();
  await expect(page.locator("#decisionApiStatus")).toBeVisible();
  await expect(page.locator("#decisionApiStatus")).toContainText("4.29.4");

  await page.locator("#decisionBackendInput").selectOption("llm");
  await expect(page.locator("#decisionApiStatus")).toBeHidden();
  await expect(page.locator("#decisionBackendInput option[value='decision']")).toHaveAttribute(
    "disabled",
    "",
  );
  await expect(page.locator("#llmDecisionOptions")).toBeVisible();
  await page.locator("#saveTopBtn").click();
  await expect.poll(() => page.evaluate(() => window.__savedConfig)).toMatchObject({
    decision_backend: "llm",
  });
  await expect.poll(() => page.evaluate(() => window.__savedConfig)).not.toHaveProperty(
    "decision_threshold",
  );
});
