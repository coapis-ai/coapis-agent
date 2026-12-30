/**
 * 执行步骤折叠卡 · ResponseStepsFold（2026-12-28）
 * ---------------------------------------------------------------------------
 * 需求（小蜜蜂 2026-12-28 拍板）：回答**完成后**，把气泡里"正文之外"的执行
 * 步骤（工具调用、思考）收进**一个**可展开的卡片，正文常驻；流式进行中照常
 * 展开，完成后自动收起。纯前端实现，后端 wire_stream 零改动。
 *
 * 注入点：SDK 正牌类型化钩子 `options.response.render({data, isLast, fallback})`
 * （core/types/IChatAnywhere.d.ts:545）。我们的 options.response 此前只用了
 * append（计划卡/资源条），render 一直空着——这里补上。
 *
 * 分组规则（mergeToolMessages 合并后）：
 *   步骤（进卡）  plugin_call / tool_call / mcp_call（+output）/ reasoning
 *   正文（常驻）  message（文本/媒体）
 *   钉在卡外      error / mcp_approval_request（审批要能点、错误是结果不是过程）
 *   跳过          heartbeat / mcp_approval_response / 未知（与 Card.js default 一致）
 *
 * 折叠卡：
 *   - 摘要头「🔧 执行过程 · N 步」+ chevron，点击展开/收起；
 *   - 自动收缩（2026-12-30 小蜜蜂拍板）：收尾正文出现（texts 非空）或运行
 *     终态（maybeDone）→ 自动收起；刷新加载历史时挂载即收起（无闪烁）；
 *     流式中默认展开、步骤在卡内依次追加；用户手动开合过则尊重其选择。
 *     **懒挂载**——收起时不渲染步骤内容，展开才 mount
 *     （顺带缓解 Tool.js 注释里"30 历史卡 = 60 编辑器锁 UI"的性能问题）；
 *   - 卡内逐项复用 SDK 同款 Tool / Reasoning 组件（中文动词标签、审批卡、
 *     DeepThinking 全部保留）。
 *
 * 何时折：`maybeDone(data)`（completed/canceled/failed）且 steps>0。
 *   流式中（in_progress/created）→ fallback() 原样渲染。
 *
 * 深导入说明：Message/Tool/Reasoning/Error/Actions/Builder 都是 SDK 内部组件
 * （全部 export default），与 Chat/index.tsx:35 深导入 ChatAnywhereMessagesContext
 * 同款先例；契约测试锁"深导入组件存在且为函数"，SDK 升级即红。
 */
import React, { useEffect, useRef, useState } from "react";
import { Avatar, Flex } from "antd";
import { ToolOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import Message from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Message";
import Tool from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Tool";
import Reasoning from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Reasoning";
import ErrorCard from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Error";
import Actions from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Actions";
import AgentScopeRuntimeResponseBuilder from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Builder";
import {
  AgentScopeRuntimeMessageType,
  AgentScopeRuntimeRunStatus,
} from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/types.js";
import { useChatAnywhereOptions } from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/Context/ChatAnywhereOptionsContext";
import type { IAgentScopeRuntimeMessage } from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/types";
import styles from "./ResponseStepsFold.module.css";

/**
 * mergeToolMessages 之后的单条消息。结构由 SDK 决定（IAgentScopeRuntimeMessage），
 * 这里只读 type/id，所以放宽成可选字段 + 索引签名；传给 SDK 组件时再 cast 回去。
 */
type MergedMessage = { id?: string; type?: string; [k: string]: unknown };

/** 传给 SDK 内部组件（Message/Tool/Reasoning/Error）的 data prop。 */
type SdkMessageData = IAgentScopeRuntimeMessage;

export interface ResponseMessageGroup {
  /** 进折叠卡的步骤（工具调用 + 思考），计数与折叠判定用。 */
  steps: MergedMessage[];
  /** 折叠卡内容（原序）：步骤 + 最后一步之前的过程正文（2026-12-29 小蜜蜂拍板：过程正文不离卡）。 */
  foldItems: MergedMessage[];
  /** 常驻收尾正文（最后一步之后的 MESSAGE）；无步骤时全部正文在此。 */
  texts: MergedMessage[];
  /** 钉在卡外的 error / 审批。 */
  pinned: MergedMessage[];
}

/** 进折叠卡的步骤类型（含 Card.js 当前不渲染但属过程的兜底类型）。 */
const STEP_TYPES: ReadonlySet<string> = new Set([
  AgentScopeRuntimeMessageType.PLUGIN_CALL,
  AgentScopeRuntimeMessageType.PLUGIN_CALL_OUTPUT,
  AgentScopeRuntimeMessageType.TOOL_CALL,
  AgentScopeRuntimeMessageType.TOOL_CALL_OUTPUT,
  AgentScopeRuntimeMessageType.MCP_CALL,
  AgentScopeRuntimeMessageType.MCP_CALL_OUTPUT,
  AgentScopeRuntimeMessageType.REASONING,
  AgentScopeRuntimeMessageType.FUNCTION_CALL,
  AgentScopeRuntimeMessageType.FUNCTION_CALL_OUTPUT,
  AgentScopeRuntimeMessageType.COMPONENT_CALL,
  AgentScopeRuntimeMessageType.COMPONENT_CALL_OUTPUT,
  AgentScopeRuntimeMessageType.MCP_LIST_TOOLS,
]);

/** 钉在卡外的类型：错误是结果、审批要能点。 */
const PINNED_TYPES: ReadonlySet<string> = new Set([
  AgentScopeRuntimeMessageType.ERROR,
  AgentScopeRuntimeMessageType.MCP_APPROVAL_REQUEST,
]);

/**
 * 把合并后的消息分成 步骤 / 正文 / 钉住 三组。
 * 纯函数，无 React 依赖，可单测。
 */
export function groupResponseMessages(
  messages: MergedMessage[],
): ResponseMessageGroup {
  const steps: MergedMessage[] = [];
  const foldItems: MergedMessage[] = [];
  const texts: MergedMessage[] = [];
  const pinned: MergedMessage[] = [];
  // 切分点 = 最后一个步骤（工具/思考）的下标：它之前的正文是过程叙述，
  // 之后的正文是收尾答案。旧版按类型分组会把交错的过程正文整体甩到
  // 收尾区、卡内只剩工具卡（2026-12-29 小蜜蜂指出的症状），故按原序切。
  let lastStepIdx = -1;
  for (let i = 0; i < messages.length; i += 1) {
    if (STEP_TYPES.has(messages[i]?.type as string)) lastStepIdx = i;
  }
  messages.forEach((m, i) => {
    const t = m?.type;
    if (PINNED_TYPES.has(t as string)) {
      pinned.push(m);
    } else if (STEP_TYPES.has(t as string)) {
      steps.push(m);
      foldItems.push(m);
    } else if (t === AgentScopeRuntimeMessageType.MESSAGE) {
      if (lastStepIdx >= 0 && i <= lastStepIdx) foldItems.push(m);
      else texts.push(m);
    }
    // heartbeat / mcp_approval_response / 未知 → 跳过（与 Card.js default 分支一致）
  });
  return { steps, foldItems, texts, pinned };
}

/**
 * 是否折叠：回答已完成（maybeDone）且至少有一个步骤。
 * 流式中或纯文本回答 → false（走 fallback 原样渲染）。
 */
export function shouldFoldResponse(
  _data: { output?: unknown; status?: string },
  groups: ResponseMessageGroup,
): boolean {
  // 2026-12-29 小蜜蜂新拍板：流式中也折——卡片一开始就显示，
  // 执行步骤在卡内依次追加，不再等 maybeDone。
  // 纯文本回答（无步骤）仍走 fallback 原样渲染。
  if (groups.steps.length === 0) return false;
  return true;
}

/** 折叠卡：摘要头 + 懒挂载的步骤列表。 */
const StepsFoldCard: React.FC<{
  items: MergedMessage[];
  stepCount: number;
  /** 收尾正文已出现或运行终态 → 自动收缩（2026-12-30 拍板）。 */
  autoCollapse?: boolean;
}> = ({
  items,
  stepCount,
  autoCollapse = false,
}) => {
  // 2026-12-30 小蜜蜂拍板②③：完成后自动收缩 + 刷新默认收缩。
  // autoCollapse 为真时挂载即收起（刷新历史无展开闪烁）；流式中由假转真
  // 时经 effect 自动收起；用户手动点过开合（userToggledRef）则尊重其选择。
  const [open, setOpen] = useState(!autoCollapse);
  const userToggledRef = useRef(false);
  useEffect(() => {
    if (autoCollapse && !userToggledRef.current) setOpen(false);
  }, [autoCollapse]);
  const handleToggle = () => {
    userToggledRef.current = true;
    setOpen((v) => !v);
  };
  const { t } = useTranslation();
  return (
    <div className={styles.foldCard} data-testid="steps-fold-card" data-fold-card="" data-open={open ? "true" : "false"}>
      <button
        type="button"
        className={styles.foldHeader}
        onClick={handleToggle}
        aria-expanded={open}
        data-testid="steps-fold-header"
      >
        <span className={styles.foldTitle}>
          <ToolOutlined />
          {t("chat.stepsFold.title", "执行过程")}
        </span>
        <span className={styles.foldCount}>
          {t("chat.stepsFold.count", "{{count}} 步", { count: stepCount })}
        </span>
        <span
          className={`${styles.foldChevron} ${open ? styles.foldChevronOpen : ""}`}
          aria-hidden
        >
          ▾
        </span>
      </button>
      {open && (
        <div className={styles.foldBody} data-testid="steps-fold-body">
          {items.map((m) =>
            m?.type === AgentScopeRuntimeMessageType.REASONING ? (
              <Reasoning data={m as unknown as SdkMessageData} key={m.id} />
            ) : m?.type === AgentScopeRuntimeMessageType.MESSAGE ? (
              <Message data={m as unknown as SdkMessageData} key={m.id} />
            ) : (
              <Tool data={m as unknown as SdkMessageData} key={m.id} />
            ),
          )}
        </div>
      )}
    </div>
  );
};

/** 折叠态的整张响应卡：avatar + 折叠卡 + 正文 + 钉住 + Actions。 */
const CoApisFoldedResponse: React.FC<{
  data: { output?: unknown; error?: unknown; [k: string]: unknown };
  isLast?: boolean;
  groups: ResponseMessageGroup;
}> = ({ data, isLast, groups }) => {
  // 无 Provider 时 useChatAnywhereOptions 的 selector 抛错被 catch 返回 {}，
  // 所以 avatar/nick 要用 string 检查兜底（测试环境无 Provider）。
  const avatar = useChatAnywhereOptions(
    (v) => (v as { welcome?: { avatar?: string } }).welcome?.avatar,
  );
  const nick = useChatAnywhereOptions(
    (v) => (v as { welcome?: { nick?: string } }).welcome?.nick,
  );
  const avatarUrl = typeof avatar === "string" ? avatar : "";
  const nickText = typeof nick === "string" ? nick : "";
  // 2026-12-30 拍板②：收尾正文出现（最后一步之后已有 MESSAGE）或运行终态
  // → 折叠卡自动收缩。texts 非空即"正文开始"，与用户描述的同时机一致。
  const autoCollapse =
    groups.texts.length > 0 ||
    AgentScopeRuntimeResponseBuilder.maybeDone(
      data as unknown as { status: AgentScopeRuntimeRunStatus },
    );
  return (
    <>
      {avatarUrl ? (
        <Flex align="center" gap={8} style={{ marginBottom: 8 }}>
          <Avatar src={avatarUrl} />
          {nickText ? <span>{nickText}</span> : null}
        </Flex>
      ) : null}
      <StepsFoldCard
        items={groups.foldItems}
        stepCount={groups.steps.length}
        autoCollapse={autoCollapse}
      />
      {groups.texts.map((m) => (
        <Message data={m as unknown as SdkMessageData} key={m.id} />
      ))}
      {groups.pinned.map((m) =>
        m?.type === AgentScopeRuntimeMessageType.ERROR ? (
          <ErrorCard data={m as unknown as SdkMessageData} key={m.id} />
        ) : (
          <Tool data={m as unknown as SdkMessageData} isApproval key={m.id} />
        ),
      )}
      {data?.error ? <ErrorCard data={data.error as never} /> : null}
      <Actions data={data as never} isLast={isLast} />
    </>
  );
};

/**
 * `options.response.render` 入口。
 * 未完成或无步骤 → fallback() 原样；已完成且有步骤 → 折叠布局。
 */
export function renderCoApisResponse({
  data,
  isLast,
  fallback,
}: {
  data: { output?: unknown; error?: unknown; status?: string; [k: string]: unknown };
  isLast?: boolean;
  fallback: () => React.ReactNode;
}): React.ReactNode {
  const messages = AgentScopeRuntimeResponseBuilder.mergeToolMessages(
    (data?.output ?? []) as never,
  ) as unknown as MergedMessage[];
  const groups = groupResponseMessages(messages);
  if (!shouldFoldResponse(data, groups)) return fallback();
  return (
    <CoApisFoldedResponse data={data} isLast={isLast} groups={groups} />
  );
}

export default StepsFoldCard;