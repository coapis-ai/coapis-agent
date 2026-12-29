/**
 * 工具卡名称中文化 · 覆盖度棘轮（2026-12-28）
 * ---------------------------------------------------------------------------
 * 钉住用户投诉：「聊天中 Skill 卡片应该显示中文」。
 *
 * 根因（实测）：聊天页用 `_ENHANCED_TOOL_NAMES` 白名单决定哪些工具走我们自己的
 * EnhancedToolCallCard；**没登记的工具落到 SDK 默认卡**，而 SDK 的标题就是裸工具名
 * （node_modules/@agentscope-ai/chat/lib/.../Response/Tool.js:52
 *   `title = (server_label ? server_label + ' / ' : '') + toolName`）。
 * `Skill` 早就在中文动词表里，却没进白名单 → 卡片标题一直是英文 "Skill"。
 *
 * 所以这条棘轮同时锁两件事，缺一件都会复发：
 *  1. 后端能跑出来的工具，**都登记进白名单**（否则中文动词表写了也用不上）；
 *  2. 这些工具**都有中文动词**（否则登记了也只能吐「调用 · 英文名」）。
 *
 * 名单尺子 = 2026-12-28 容器内实测：
 *  - `coapis.agents.tools.registry.get_registered_tools()` → 33 个（c2a_render_card
 *    另走 C2AToolCard，不在本棘轮内）
 *  - `agentscope.tool._task` 原生四件套 TaskCreate/Get/List/Update
 *  - 计划族与框架元工具（v1_plan_notebook / compat toolkit / Skill / call_mcp）
 */
import { existsSync, readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { TOOL_VERB_LABELS_ZH, toolStepLabel } from "../toolLabels";

const BACKEND_TOOLS: string[] = [
  // ── 后端注册工具（registry 实测）──
  "append_file",
  "browser_use",
  "chat_with_agent",
  "check_agent_task",
  "code_exec",
  "convert_file",
  "cron_scheduler",
  "desktop_screenshot",
  "doc_reader",
  "edit_file",
  "execute_shell_command",
  "get_current_time",
  "get_token_usage",
  "git_ops",
  "glob_search",
  "grep_search",
  "install_dependency",
  "list_agents",
  "read_file",
  "record_daily_memory",
  "resource_search",
  "send_file_to_user",
  "session_search",
  "set_user_timezone",
  "skill_manager",
  "spawn_subagent",
  "submit_to_agent",
  "todo_tool",
  "tool_stats",
  "view_image",
  "view_video",
  "web_search",
  "write_file",
  // ── 原生 Task 四件套 ──
  "TaskCreate",
  "TaskGet",
  "TaskList",
  "TaskUpdate",
  // ── 计划族与框架元工具 ──
  "create_plan",
  "revise_current_plan",
  "finish_plan",
  "finish_subtask",
  "update_subtask_state",
  "view_historical_plans",
  "recover_historical_plan",
  "reset_tools",
  "reset_equipped_tools",
  "Skill",
  "call_mcp",
  "use_metadataskill",
];

// jsdom 环境里 import.meta.url 不是 file: 协议，拿不到可靠目录，改为按候选路径定位。
function locateChatIndex(): string {
  const candidates = [
    "src/pages/Chat/index.tsx",                // cwd = client/（npm run test:run）
    "client/src/pages/Chat/index.tsx",         // cwd = 仓库根
    "../client/src/pages/Chat/index.tsx",      // cwd = client/src/...
  ];
  for (const c of candidates) {
    if (existsSync(c)) return c;
  }
  throw new Error(`没能定位 Chat/index.tsx， Tried: ${candidates.join(", ")}`);
}

function registeredToolNames(): string[] {
  const src = readFileSync(locateChatIndex(), "utf-8");
  const m = src.match(/const _ENHANCED_TOOL_NAMES = \[([\s\S]*?)\n\];/);
  if (!m) {
    throw new Error("没能在 Chat/index.tsx 里定位 _ENHANCED_TOOL_NAMES —— 常量被改名了？");
  }
  return [...m[1].matchAll(/'([^']+)'/g)].map((x) => x[1]);
}

describe("工具卡名称中文化 · 覆盖度棘轮", () => {
  it("后端每个工具都登记进增强卡片白名单（漏登 = 落 SDK 默认卡吐裸英文名）", () => {
    const registered = new Set(registeredToolNames());
    // c2a_render_card 单独注册为 C2AToolCard，不走这条白名单
    registered.add("c2a_render_card");
    const missing = BACKEND_TOOLS.filter((n) => !registered.has(n));
    expect(missing).toEqual([]);
  });

  it("后端每个工具都有中文动词（漏配 = 只能吐「调用 · 英文名」）", () => {
    const missing = BACKEND_TOOLS.filter((n) => !TOOL_VERB_LABELS_ZH[n]);
    expect(missing).toEqual([]);
  });

  it("中文环境下这些工具的标题都不是裸英文名", () => {
    const bare = BACKEND_TOOLS.filter((n) => toolStepLabel(n, "zh") === n);
    expect(bare).toEqual([]);
  });

  it("白名单里的工具也都有中文动词（防反向漏配）", () => {
    const missing = registeredToolNames().filter((n) => !TOOL_VERB_LABELS_ZH[n]);
    expect(missing).toEqual([]);
  });
});