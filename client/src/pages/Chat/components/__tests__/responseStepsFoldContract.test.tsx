/**
 * 执行步骤折叠卡契约锁 · ResponseStepsFold（2026-12-28）
 * ---------------------------------------------------------------------------
 * 钉住小蜜蜂 2026-12-28 拍板的四件事：
 *  1. **分组**：mergeToolMessages 之后，工具调用/思考进折叠卡，正文常驻，
 *     error/审批钉在卡外，heartbeat/未知跳过；
 *  2. **何时折**：至少一个步骤就折（2026-12-29 小蜜蜂新拍板：流式中也折，
 *     卡片一开始就显示、步骤在卡内依次追加）；纯文本回答走 fallback 原样渲染；
 *  3. **折叠卡交互**：摘要头显示「执行过程 · N 步」，流式中默认展开，点击
 *     收起卸载步骤内容（懒挂载），再点展开；2026-12-30 小蜜蜂拍板：收尾
 *     正文出现或运行终态 → 自动收缩；刷新挂载即收缩；手动开合后尊重用户；
 *  4. **深导入存在性**：Message/Tool/Reasoning/Error/Actions/Builder 都是
 *     SDK 内部组件，深导入路径变了即红（SDK 升级哨兵）。
 *
 * 断言对着真实渲染的 DOM 与纯函数返回值写，不锁 CSS 类名。
 */
import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  groupResponseMessages,
  shouldFoldResponse,
  renderCoApisResponse,
} from "../ResponseStepsFold";
import {
  AgentScopeRuntimeMessageType,
  AgentScopeRuntimeRunStatus,
} from "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/types.js";

// 折叠卡内的步骤组件用桩替换：只验"展开才挂载、收起卸载"的懒挂载行为，
// 不牵动 Tool/Reasoning 的真实渲染（它们各自的契约测试在别处）。
vi.mock(
  "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Tool",
  () => ({
    default: ({ data }: { data: { id?: string } }) => (
      <div data-testid={`tool-${data?.id}`}>tool</div>
    ),
  }),
);
vi.mock(
  "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Reasoning",
  () => ({
    default: ({ data }: { data: { id?: string } }) => (
      <div data-testid={`reasoning-${data?.id}`}>reasoning</div>
    ),
  }),
);
vi.mock(
  "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Message",
  () => ({
    default: ({ data }: { data: { id?: string } }) => (
      <div data-testid={`message-${data?.id}`}>message</div>
    ),
  }),
);
vi.mock(
  "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Error",
  () => ({
    default: ({ data }: { data: { id?: string } }) => (
      <div data-testid={`error-${data?.id}`}>error</div>
    ),
  }),
);
vi.mock(
  "@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Actions",
  () => ({
    default: () => <div data-testid="response-actions">actions</div>,
  }),
);

const msg = (id: string, type: string) => ({ id, type });

describe("groupResponseMessages 分组", () => {
  it("工具调用/思考进步骤组，正文进 texts，error/审批钉住，heartbeat 跳过", () => {
    const groups = groupResponseMessages([
      msg("t1", AgentScopeRuntimeMessageType.PLUGIN_CALL),
      msg("t1o", AgentScopeRuntimeMessageType.PLUGIN_CALL_OUTPUT),
      msg("r1", AgentScopeRuntimeMessageType.REASONING),
      msg("m1", AgentScopeRuntimeMessageType.MESSAGE),
      msg("e1", AgentScopeRuntimeMessageType.ERROR),
      msg("a1", AgentScopeRuntimeMessageType.MCP_APPROVAL_REQUEST),
      msg("h1", AgentScopeRuntimeMessageType.HEARTBEAT),
    ]);
    expect(groups.steps.map((m) => m.id)).toEqual(["t1", "t1o", "r1"]);
    expect(groups.foldItems.map((m) => m.id)).toEqual(["t1", "t1o", "r1"]);
    expect(groups.texts.map((m) => m.id)).toEqual(["m1"]);
    expect(groups.pinned.map((m) => m.id)).toEqual(["e1", "a1"]);
  });

  it("过程正文与步骤交错时按原序进折叠卡，收尾正文常驻（2026-12-29 拍板）", () => {
    const groups = groupResponseMessages([
      msg("m1", AgentScopeRuntimeMessageType.MESSAGE),
      msg("t1", AgentScopeRuntimeMessageType.PLUGIN_CALL),
      msg("m2", AgentScopeRuntimeMessageType.MESSAGE),
      msg("t2", AgentScopeRuntimeMessageType.REASONING),
      msg("m3", AgentScopeRuntimeMessageType.MESSAGE),
    ]);
    expect(groups.foldItems.map((m) => m.id)).toEqual(["m1", "t1", "m2", "t2"]);
    expect(groups.texts.map((m) => m.id)).toEqual(["m3"]);
    expect(groups.steps.map((m) => m.id)).toEqual(["t1", "t2"]);
  });

  it("最后一步之后无正文 → 折叠卡承载全部正文，常驻区为空", () => {
    const groups = groupResponseMessages([
      msg("m1", AgentScopeRuntimeMessageType.MESSAGE),
      msg("t1", AgentScopeRuntimeMessageType.PLUGIN_CALL),
    ]);
    expect(groups.foldItems.map((m) => m.id)).toEqual(["m1", "t1"]);
    expect(groups.texts).toHaveLength(0);
  });

  it("mcp_call / tool_call 及其 output 都进步骤组", () => {
    const groups = groupResponseMessages([
      msg("c1", AgentScopeRuntimeMessageType.MCP_CALL),
      msg("c1o", AgentScopeRuntimeMessageType.MCP_CALL_OUTPUT),
      msg("c2", AgentScopeRuntimeMessageType.TOOL_CALL),
      msg("c2o", AgentScopeRuntimeMessageType.TOOL_CALL_OUTPUT),
    ]);
    expect(groups.steps).toHaveLength(4);
    expect(groups.foldItems).toHaveLength(4);
    expect(groups.texts).toHaveLength(0);
    expect(groups.pinned).toHaveLength(0);
  });

  it("空输入 → 三组皆空", () => {
    const groups = groupResponseMessages([]);
    expect(groups.steps).toHaveLength(0);
    expect(groups.texts).toHaveLength(0);
    expect(groups.pinned).toHaveLength(0);
  });
});

describe("shouldFoldResponse 折叠判定", () => {
  const steps = [msg("t1", AgentScopeRuntimeMessageType.PLUGIN_CALL)];
  const groups = { steps, foldItems: steps, texts: [], pinned: [] };

  it("已完成 + 有步骤 → 折", () => {
    expect(
      shouldFoldResponse(
        { status: AgentScopeRuntimeRunStatus.Completed },
        groups,
      ),
    ).toBe(true);
  });

  it("流式中（in_progress）+ 有步骤 → 也折（卡片一开始就显示，2026-12-29 新拍板）", () => {
    expect(
      shouldFoldResponse(
        { status: AgentScopeRuntimeRunStatus.InProgress },
        groups,
      ),
    ).toBe(true);
  });

  it("已完成 + 无步骤（纯文本回答）→ 不折", () => {
    expect(
      shouldFoldResponse(
        { status: AgentScopeRuntimeRunStatus.Completed },
        { steps: [], foldItems: [], texts: [], pinned: [] },
      ),
    ).toBe(false);
  });
});

describe("renderCoApisResponse 入口", () => {
  const completedData = {
    id: "run-1",
    status: AgentScopeRuntimeRunStatus.Completed,
    output: [
      {
        id: "call-1",
        type: AgentScopeRuntimeMessageType.PLUGIN_CALL,
        // mergeToolMessages 要求 tool input 消息的 content[0].data 带 call_id/name
        // （Builder.js:234 content.data.call_id）——真实 wire_stream 的 plugin_call
        // content[0] 是 DataContent{type:"data", data:{call_id,name,arguments}}。
        content: [
          {
            type: "data",
            data: { call_id: "call-1", name: "web_search", arguments: "" },
          },
        ],
      },
      {
        id: "msg-1",
        type: AgentScopeRuntimeMessageType.MESSAGE,
        content: [{ type: "text", text: "答案" }],
      },
    ],
  };

  it("已完成 + 有步骤 → 走折叠布局，不调 fallback", () => {
    const fallback = vi.fn(() => <div>fallback</div>);
    render(
      <>{renderCoApisResponse({ data: completedData, fallback })}</>,
    );
    expect(fallback).not.toHaveBeenCalled();
    expect(screen.getByTestId("steps-fold-card")).toBeInTheDocument();
    expect(screen.getByTestId("message-msg-1")).toBeInTheDocument();
  });

  it("已完成+有收尾正文 → 挂载即收缩（2026-12-30 拍板③刷新场景），展开才挂载过程正文", () => {
    const data = {
      id: "run-2",
      status: AgentScopeRuntimeRunStatus.Completed,
      output: [
        {
          id: "m-pre",
          type: AgentScopeRuntimeMessageType.MESSAGE,
          content: [{ type: "text", text: "过程正文" }],
        },
        {
          id: "call-2",
          type: AgentScopeRuntimeMessageType.PLUGIN_CALL,
          content: [
            { type: "data", data: { call_id: "call-2", name: "web_search", arguments: "" } },
          ],
        },
        {
          id: "m-post",
          type: AgentScopeRuntimeMessageType.MESSAGE,
          content: [{ type: "text", text: "收尾正文" }],
        },
      ],
    };
    render(
      <>{renderCoApisResponse({ data, fallback: () => <div>fallback</div> })}</>,
    );
    // 默认收缩（有收尾正文 → autoCollapse）：过程正文未挂载（懒挂载）
    expect(screen.queryByTestId("steps-fold-body")).not.toBeInTheDocument();
    expect(screen.queryByTestId("message-m-pre")).not.toBeInTheDocument();
    // 收尾正文常驻卡外
    expect(screen.getByTestId("message-m-post")).toBeInTheDocument();
    // 点展开：过程正文挂载
    fireEvent.click(screen.getByTestId("steps-fold-header"));
    expect(screen.getByTestId("steps-fold-body")).toBeInTheDocument();
    expect(screen.getByTestId("message-m-pre")).toBeInTheDocument();
    expect(screen.getByTestId("message-m-post")).toBeInTheDocument();
    // 再点收起：过程正文卸载，收尾正文仍常驻
    fireEvent.click(screen.getByTestId("steps-fold-header"));
    expect(screen.queryByTestId("message-m-pre")).not.toBeInTheDocument();
    expect(screen.getByTestId("message-m-post")).toBeInTheDocument();
  });

  it("流式中 + 有步骤 → 也走折叠布局（卡片一开始就显示，2026-12-29 新拍板）", () => {
    const fallback = vi.fn(() => <div>fallback</div>);
    render(
      <>{renderCoApisResponse({ data: { ...completedData, status: AgentScopeRuntimeRunStatus.InProgress }, fallback })}</>,
    );
    expect(fallback).not.toHaveBeenCalled();
    expect(screen.getByTestId("steps-fold-card")).toBeInTheDocument();
  });

  it("流式中 + 无步骤（纯文本）→ 调 fallback 原样渲染", () => {
    const fallback = vi.fn(() => <div>fallback</div>);
    render(
      <>{renderCoApisResponse({ data: { id: "r2", status: AgentScopeRuntimeRunStatus.InProgress, output: [{ id: "m", type: AgentScopeRuntimeMessageType.MESSAGE, content: [{ type: "text", text: "hi" }] }] }, fallback })}</>,
    );
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(screen.getByText("fallback")).toBeInTheDocument();
    expect(screen.queryByTestId("steps-fold-card")).not.toBeInTheDocument();
  });

  it("已完成 + 纯文本（无步骤）→ 调 fallback", () => {
    const fallback = vi.fn(() => <div>fallback</div>);
    render(
      <>{renderCoApisResponse({ data: { id: "r", status: AgentScopeRuntimeRunStatus.Completed, output: [{ id: "m", type: AgentScopeRuntimeMessageType.MESSAGE, content: [{ type: "text", text: "hi" }] }] }, fallback })}</>,
    );
    expect(fallback).toHaveBeenCalledTimes(1);
  });
});

describe("StepsFoldCard 折叠交互", () => {
  it("摘要头显示「执行过程 · N 步」，未传 autoCollapse 时默认展开，点击收起卸载步骤，再点展开", async () => {
    const { default: StepsFoldCard } = await import("../ResponseStepsFold");
    const steps = [
      msg("t1", AgentScopeRuntimeMessageType.PLUGIN_CALL),
      msg("r1", AgentScopeRuntimeMessageType.REASONING),
    ];
    render(<StepsFoldCard items={steps} stepCount={steps.length} />);

    // 摘要头：标题 + 计数
    expect(screen.getByTestId("steps-fold-card")).toBeInTheDocument();
    expect(screen.getByText("执行过程")).toBeInTheDocument();
    expect(screen.getByText("2 步")).toBeInTheDocument();

    // 默认展开（2026-12-29 新拍板）：步骤内容立即挂载
    expect(screen.getByTestId("steps-fold-body")).toBeInTheDocument();
    expect(screen.getByTestId("tool-t1")).toBeInTheDocument();
    expect(screen.getByTestId("reasoning-r1")).toBeInTheDocument();

    // 点击收起
    fireEvent.click(screen.getByTestId("steps-fold-header"));
    expect(screen.queryByTestId("steps-fold-body")).not.toBeInTheDocument();
    expect(screen.queryByTestId("tool-t1")).not.toBeInTheDocument();

    // 再点展开
    fireEvent.click(screen.getByTestId("steps-fold-header"));
    expect(screen.getByTestId("steps-fold-body")).toBeInTheDocument();
  });

  it("过程正文（MESSAGE）在折叠卡内渲染 Message，计数仍按步骤口径", async () => {
    const { default: StepsFoldCard } = await import("../ResponseStepsFold");
    const items = [
      msg("m1", AgentScopeRuntimeMessageType.MESSAGE),
      msg("t1", AgentScopeRuntimeMessageType.PLUGIN_CALL),
    ];
    render(<StepsFoldCard items={items} stepCount={1} />);
    expect(screen.getByTestId("message-m1")).toBeInTheDocument();
    expect(screen.getByTestId("tool-t1")).toBeInTheDocument();
    expect(screen.getByText("1 步")).toBeInTheDocument();
  });
});

describe("自动收缩（2026-12-30 小蜜蜂拍板②③）", () => {
  const stepOnly = {
    id: "run-3",
    status: AgentScopeRuntimeRunStatus.InProgress,
    output: [
      {
        id: "call-3",
        type: AgentScopeRuntimeMessageType.PLUGIN_CALL,
        content: [
          { type: "data", data: { call_id: "call-3", name: "web_search", arguments: "" } },
        ],
      },
    ],
  };
  const withClosing = {
    ...stepOnly,
    output: [
      ...stepOnly.output,
      {
        id: "m-close",
        type: AgentScopeRuntimeMessageType.MESSAGE,
        content: [{ type: "text", text: "收尾正文" }],
      },
    ],
  };
  const renderData = (data: { id: string; status: AgentScopeRuntimeRunStatus; output: unknown[] }) =>
    render(<>{renderCoApisResponse({ data, fallback: () => <div>fallback</div> })}</>);

  it("流式中无收尾正文 → 默认展开，步骤在卡内挂载", () => {
    renderData(stepOnly);
    expect(screen.getByTestId("steps-fold-body")).toBeInTheDocument();
    expect(screen.getByTestId("tool-call-3")).toBeInTheDocument();
  });

  it("收尾正文出现（流式 → texts 非空）→ 自动收缩，收尾正文常驻卡外", () => {
    const { rerender } = render(
      <>{renderCoApisResponse({ data: stepOnly, fallback: () => <div>fallback</div> })}</>,
    );
    expect(screen.getByTestId("steps-fold-body")).toBeInTheDocument();
    rerender(
      <>{renderCoApisResponse({ data: withClosing, fallback: () => <div>fallback</div> })}</>,
    );
    // 自动收缩：卡体卸载，摘要头保留，收尾正文常驻卡外
    expect(screen.queryByTestId("steps-fold-body")).not.toBeInTheDocument();
    expect(screen.getByTestId("steps-fold-header")).toBeInTheDocument();
    expect(screen.getByTestId("message-m-close")).toBeInTheDocument();
  });

  it("用户手动开合过后 → 收尾正文到达不强制收缩（尊重用户选择）", () => {
    const { rerender } = render(
      <>{renderCoApisResponse({ data: stepOnly, fallback: () => <div>fallback</div> })}</>,
    );
    fireEvent.click(screen.getByTestId("steps-fold-header")); // 手动收起
    fireEvent.click(screen.getByTestId("steps-fold-header")); // 手动展开 → userToggled
    rerender(
      <>{renderCoApisResponse({ data: withClosing, fallback: () => <div>fallback</div> })}</>,
    );
    // 尊重用户选择：保持展开，不被自动收缩强制收起
    expect(screen.getByTestId("steps-fold-body")).toBeInTheDocument();
  });

  it("终态但无收尾正文（failed）→ 挂载即收缩", () => {
    renderData({ ...stepOnly, status: AgentScopeRuntimeRunStatus.Failed });
    expect(screen.queryByTestId("steps-fold-body")).not.toBeInTheDocument();
    expect(screen.getByTestId("steps-fold-header")).toBeInTheDocument();
  });

  it("挂载即收缩场景下摘要头计数正确（刷新历史）", () => {
    renderData(withClosing);
    expect(screen.getByTestId("steps-fold-header")).toBeInTheDocument();
    expect(screen.getByText("1 步")).toBeInTheDocument();
    expect(screen.queryByTestId("steps-fold-body")).not.toBeInTheDocument();
  });
});

describe("收缩缩宽 / 展开满宽（2026-12-30 小蜜蜂拍板④）", () => {
  const streaming = {
    id: "run-w1",
    status: AgentScopeRuntimeRunStatus.InProgress,
    output: [
      {
        id: "call-w1",
        type: AgentScopeRuntimeMessageType.PLUGIN_CALL,
        content: [
          { type: "data", data: { call_id: "call-w1", name: "web_search", arguments: "" } },
        ],
      },
    ],
  };
  type WData = {
    id: string;
    status: AgentScopeRuntimeRunStatus;
    output: unknown[];
  };
  const renderW = (data: WData) =>
    render(<>{renderCoApisResponse({ data, fallback: () => <div>fallback</div> })}</>);

  it("展开态 data-open=true；手动收缩变 false；再展开恢复 true", () => {
    renderW(streaming);
    expect(screen.getByTestId("steps-fold-card")).toHaveAttribute("data-open", "true");
    fireEvent.click(screen.getByTestId("steps-fold-header"));
    expect(screen.getByTestId("steps-fold-card")).toHaveAttribute("data-open", "false");
    fireEvent.click(screen.getByTestId("steps-fold-header"));
    expect(screen.getByTestId("steps-fold-card")).toHaveAttribute("data-open", "true");
  });

  it("自动收缩（收尾正文出现）后 data-open=false，联动 CSS 缩为 chip 宽", () => {
    const withClosing: WData = {
      ...streaming,
      output: [
        ...streaming.output,
        {
          id: "m-w-close",
          type: AgentScopeRuntimeMessageType.MESSAGE,
          content: [{ type: "text", text: "收尾正文" }],
        },
      ],
    };
    const { rerender } = render(
      <>{renderCoApisResponse({ data: streaming, fallback: () => <div>fallback</div> })}</>,
    );
    expect(screen.getByTestId("steps-fold-card")).toHaveAttribute("data-open", "true");
    rerender(<>{renderCoApisResponse({ data: withClosing, fallback: () => <div>fallback</div> })}</>);
    expect(screen.getByTestId("steps-fold-card")).toHaveAttribute("data-open", "false");
  });

  it("刷新历史（挂载即收缩）data-open=false", () => {
    renderW({ ...streaming, status: AgentScopeRuntimeRunStatus.Completed });
    expect(screen.getByTestId("steps-fold-card")).toHaveAttribute("data-open", "false");
  });
});

describe("SDK 深导入存在性（升级哨兵）", () => {
  it("Message/Tool/Reasoning/Error/Actions/Builder 深导入均为函数", async () => {
    const Message = (
      await vi.importActual<
        typeof import("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Message")
      >("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Message")
    ).default;
    const Tool = (
      await vi.importActual<
        typeof import("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Tool")
      >("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Tool")
    ).default;
    const Reasoning = (
      await vi.importActual<
        typeof import("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Reasoning")
      >("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Reasoning")
    ).default;
    const ErrorCard = (
      await vi.importActual<
        typeof import("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Error")
      >("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Error")
    ).default;
    const Actions = (
      await vi.importActual<
        typeof import("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Actions")
      >("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Actions")
    ).default;
    const Builder = (
      await vi.importActual<
        typeof import("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Builder")
      >("@agentscope-ai/chat/lib/AgentScopeRuntimeWebUI/core/AgentScopeRuntime/Response/Builder")
    ).default;

    // Message/Tool 是 React.memo 包裹（typeof "object"），Reasoning/Error/Actions
    // 是普通函数组件（typeof "function"）。哨兵只要求"是有效组件、非 undefined"。
    for (const [name, mod] of [
      ["Message", Message],
      ["Tool", Tool],
      ["Reasoning", Reasoning],
      ["Error", ErrorCard],
      ["Actions", Actions],
    ] as const) {
      expect(mod, name).toBeTruthy();
      expect(
        ["function", "object"].includes(typeof mod),
        `${name} 应为函数或 memo/forwardRef 对象`,
      ).toBe(true);
    }
    // Builder 是 class（编译后 typeof "function"），静态方法 mergeToolMessages/maybeDone。
    expect(typeof Builder).toBe("function");
    expect(typeof Builder.mergeToolMessages).toBe("function");
    expect(typeof Builder.maybeDone).toBe("function");
  });
});