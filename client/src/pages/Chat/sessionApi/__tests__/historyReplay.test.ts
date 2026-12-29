/**
 * 历史回放契约锁 · 全量分页 + 附件富化副本去重
 * ---------------------------------------------------------------------------
 * 钉住 2026-12-29 用户报障的根因面：
 *  - 超长会话（>50 条）回放丢开头 → fetchFullHistory 分页（本文件不 mock 网络，
 *    分页逻辑由浏览器端到端验收；这里锁纯函数部分）
 *  - 后端每用户轮次双写（纯文本 + 附件富化版带内部路径）→ 回放只展示纯文本版，
 *    不重复气泡、不泄漏内部路径
 *  - 保守红线：孤立富化消息（无纯文本 counterpart）绝不吞
 */
import { describe, expect, it } from "vitest";
import { convertMessages, dedupeEnrichedUserMessages } from "../index";
import type { Message } from "../../../../api/types/chat";

const enriched = (plain: string, name = "报告.docx"): string =>
  `${plain}[附件文件：${name}]\n内部本地路径（仅供工具调用传参，严禁在回复中复述）：/apps/ai/coapis/workspaces/u/files/${name}\n该文件已保存在服务器本地，可用 doc_reader 工具读取并分析其内容。`;

const msg = (role: string, content: unknown, id: string): Message => ({
  role,
  content,
  id,
  status: "completed",
  metadata: null,
  type: "message",
});

const blocks = (text: string) => [
  { type: "text", text, index: 0, delta: false },
];

describe("dedupeEnrichedUserMessages", () => {
  it("丢弃纯文本版之后的富化副本（字符串内容）", () => {
    const input = [
      msg("user", "解析附件内容的真实和正确性", "m1"),
      msg("user", enriched("解析附件内容的真实和正确性"), "m2"),
    ];
    expect(dedupeEnrichedUserMessages(input)).toHaveLength(1);
  });

  it("丢弃富化副本（block 列表内容）", () => {
    const plain = "解析附件内容的真实和正确性";
    const input = [
      msg("user", blocks(plain), "m1"),
      msg("user", blocks(enriched(plain)), "m2"),
    ];
    expect(dedupeEnrichedUserMessages(input)).toHaveLength(1);
  });

  it("两个轮次的富化副本都丢，用户消息各留一条", () => {
    const input = [
      msg("user", "第一条", "m1"),
      msg("user", enriched("第一条"), "m2"),
      msg("assistant", "回复", "m3"),
      msg("user", "第二条", "m4"),
      msg("user", enriched("第二条", "图.png"), "m5"),
    ];
    const out = dedupeEnrichedUserMessages(input);
    expect(out).toHaveLength(3);
    expect(out.map((m) => m.id)).toEqual(["m1", "m3", "m4"]);
  });

  it("连续两条不同的用户消息原样保留", () => {
    const input = [
      msg("user", "你好", "m1"),
      msg("user", "在吗", "m2"),
    ];
    expect(dedupeEnrichedUserMessages(input)).toHaveLength(2);
  });

  it("孤立富化消息（无纯文本 counterpart）保留，不吞用户消息", () => {
    const input = [
      msg("assistant", "回复", "m1"),
      msg("user", enriched("孤立的", "x.pdf"), "m2"),
    ];
    expect(dedupeEnrichedUserMessages(input)).toHaveLength(2);
  });

  it("富化版不是前缀扩展时不丢（防误伤）", () => {
    const input = [
      msg("user", "解析附件", "m1"),
      msg("user", "完全不同的另一句话[附件文件：x]", "m2"),
    ];
    expect(dedupeEnrichedUserMessages(input)).toHaveLength(2);
  });
});

describe("convertMessages 回放去重", () => {
  it("双写轮次回放后每个用户轮次只出一张 request card", () => {
    const input = [
      msg("user", "解析附件内容的真实和正确性", "m1"),
      msg("user", enriched("解析附件内容的真实和正确性"), "m2"),
      msg("assistant", blocks("好的"), "m3"),
    ];
    const out = convertMessages(input);
    const userCards = out.filter(
      (m) => m.role === "user" && m.cards?.[0]?.code === "AgentScopeRuntimeRequestCard",
    );
    expect(userCards).toHaveLength(1);
    // 用户气泡文本里不许出现内部路径
    const dumped = JSON.stringify(userCards);
    expect(dumped).not.toContain("内部本地路径");
  });

  it("无富化副本时回放不丢用户消息", () => {
    const input = [
      msg("user", "你好", "m1"),
      msg("assistant", blocks("hi"), "m2"),
      msg("user", "在吗", "m3"),
    ];
    const out = convertMessages(input);
    const userCards = out.filter(
      (m) => m.role === "user" && m.cards?.[0]?.code === "AgentScopeRuntimeRequestCard",
    );
    expect(userCards).toHaveLength(2);
  });
});