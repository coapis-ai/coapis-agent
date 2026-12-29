import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Spin, Input, Tooltip } from "antd";
import { RightOutlined } from "@ant-design/icons";
import { FixedSizeList, type ListChildComponentProps } from "react-window";
import { IconButton } from "@agentscope-ai/design";
import { SparkOperateRightLine } from "@agentscope-ai/icons";
import {
  useChatAnywhereSessionsState,
  type IAgentScopeRuntimeWebUISession,
} from "@agentscope-ai/chat";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router-dom";
import type { ChatStatus } from "../../../../api/types/chat";
import { chatApi } from "../../../../api/modules/chat";
import sessionApi from "../../sessionApi";
import ChatSessionItem, {
  // One time formatter for the whole list: the compact ladder the item
  // renders (time today / 昨天 / 10-21 / 2025-10-21), full stamp in the
  // tooltip. A full "14:23" here read as "today 14:23" by people who saw a
  // chat from last Tuesday.
  formatActivityTime,
} from "../ChatSessionItem";
import { useAgentStore } from "../../../../stores/agentStore";
import { getChannelLabel } from "../../../Control/Channels/components";
import {
  ContextMenu,
  useContextMenu,
  type ContextMenuItem,
} from "../../../../components/ContextMenu";
import styles from "./index.module.less";

/** Fixed height of each session item in pixels (matches CSS min-height) */
/**
 * Fixed height of each session item in pixels (matches CSS min-height).
 *
 * B2 moved 编辑/删除/置顶 out of the title area into their own row under the
 * meta line, so a row is 104px: 12 top padding + 30 title + 20 meta
 * + 24 action row + 1 border + 17 slack.
 */
const ITEM_HEIGHT = 104;

/**
 * 左栏分页（B5）：首屏只取一页 10 条，滚到底或点"加载更多"才要下一页。
 *
 * 10 而不是 20：一屏可视约 6 行，10 条已经覆盖"今日 + 昨天"，剩下的都是要
 * 滚动才看得见的。首屏要传多少条不改变后端构建整表的开销（分页在后端切窗后
 * 才成立），所以这一页取小、后面按需要，比一次要 20 条更贴近真实使用。
 */
const PAGE_SIZE = 10;

/** Data passed to each row via FixedSizeList's itemData prop */
interface SessionRowData {
  sortedSessions: ExtendedChatSession[];
  currentSessionId: string | undefined;
  /** 左栏形态判定当前会话用（后端 UUID）；见 Props.currentBackendId */
  currentBackendId?: string | null;
  editingSessionId: string | null;
  editValue: string;
  t: ReturnType<typeof useTranslation>["t"];
  handleSessionClick: (sessionId: string) => void;
  handleEditStart: (sessionId: string, currentName: string) => void;
  handleDelete: (sessionId: string) => void;
  handlePinToggle: (sessionId: string) => void;
  handleEditChange: (value: string) => void;
  handleEditSubmit: () => void;
  handleEditCancel: () => void;
  handleItemContextMenu: (sessionId: string, event: React.MouseEvent) => void;
  // 批次 B2：caret 长在标题行、面板在行下，展开态得从上层传下来
  expandedId: string | null;
  /**
   * v17 · F1：入参**只认后端 id**。
   *
   * 此前这条线上传的是前端 `session.id`（本地时间戳形态），而展开态、资源
   * 面板取数、当前会话高亮三处全部按后端 UUID 记账 —— 一把尺子量两件事，
   * 点 caret 就是把"前端 id"塞进"后端 id 的槽"，判定必然错位。
   */
  onToggleExpand: (backendId: string | null) => void;
}

/**
 * 单行会话（浮层与左栏共用一份渲染，避免两处各写一套 props 映射）。
 * `extra`：左栏形态挂在当前会话行下方的内容（会话资源面板，批次 D2）。
 */
const SessionLine = React.memo(function SessionLine({
  session,
  data,
  extra,
}: {
  session: ExtendedChatSession;
  data: SessionRowData;
  extra?: React.ReactNode;
}) {
  const channelKey = session.channel?.trim() || "";
  const channelLabel = channelKey
    ? getChannelLabel(channelKey, data.t)
    : undefined;
  const isEditing = data.editingSessionId === session.id;
  /**
   * v17 · F1（拍板 D1-A）：caret **只挂当前会话那一行**。
   *
   * 三个坑一起收：
   * 1. caret 此前只在 `extra` 存在时才渲染 → 用户一收起，caret 整枚消失，
   *    再也点不开（第 1 条反馈里"收起后点不开"就是它）；
   * 2. 展开位此前比对前端 `session.id`，与资源面板取数用的后端 UUID 两把
   *    尺子打架 → 面板挂错行、或挂了不显示；
   * 3. 逐行挂 caret = 左栏 20 行 20 个箭头，全是噪音（小蜜蜂："不要给我
   *    非常多问题和尾巴"）。
   * 现在 caret 常驻当前会话行（收起也在），展开位与资源面板同用后端 id。
   */
  const backendId = getBackendId(session);
  const showCaret =
    !!backendId &&
    !!data.currentBackendId &&
    backendId === data.currentBackendId;
  const expanded = showCaret && data.expandedId === backendId;

  return (
    <div className={styles.lineWrap} data-backend-id={backendId ?? undefined}>
      <ChatSessionItem
        sessionId={session.id!}
        name={session.name || "New Chat"}
        time={
          formatActivityTime(session.updatedAt ?? session.createdAt ?? null) ??
          ""
        }
        updatedAt={session.updatedAt ?? session.createdAt ?? null}
        channelKey={channelKey || undefined}
        channelLabel={channelLabel}
        chatStatus={session.status}
        generating={session.generating}
        pinned={session.pinned ?? false}
        active={
          data.currentBackendId
            ? getBackendId(session) === data.currentBackendId
            : session.id === data.currentSessionId
        }
        editing={isEditing}
        editValue={isEditing ? data.editValue : undefined}
        onClick={data.handleSessionClick}
        onEdit={data.handleEditStart}
        onDelete={data.handleDelete}
        onPin={data.handlePinToggle}
        onEditChange={data.handleEditChange}
        onEditSubmit={data.handleEditSubmit}
        onEditCancel={data.handleEditCancel}
        onContextMenu={data.handleItemContextMenu}
        // 批次 B2：caret 挂在标题行末尾。原来它长在资源面板头部
        // （"会话资源"标题 + caret），和会话本身割裂，已删。
        // v17 · F1：判定改看 `showCaret`（当前会话行常驻一枚），不再看
        // `extra` —— 看 extra 的话收起即无 caret，用户点不开第二回。
        expandSlot={
          showCaret ? (
            <Tooltip
              title={
                expanded
                  ? data.t("chat.collapseSessionResources", "收起会话资源")
                  : data.t("chat.expandSessionResources", "展开会话资源")
              }
              mouseEnterDelay={0.6}
            >
              <span
                role="button"
                tabIndex={0}
                className={styles.expandCaret}
                aria-expanded={expanded}
                aria-controls={`chat-res-${session.id}`}
                aria-label={
                  expanded
                    ? data.t("chat.collapseSessionResources", "收起会话资源")
                    : data.t("chat.expandSessionResources", "展开会话资源")
                }
                onClick={(e) => {
                  e.stopPropagation();
                  data.onToggleExpand(backendId);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    e.stopPropagation();
                    data.onToggleExpand(backendId);
                  }
                }}
              >
                <RightOutlined
                  className={expanded ? styles.caretOpen : styles.caret}
                />
              </span>
            </Tooltip>
          ) : undefined
        }
        footerSlot={extra}
      />
    </div>
  );
});

/** 虚拟化行（浮层形态）：定高壳 + 共用行渲染 */
const SessionRow = React.memo(function SessionRow({
  index,
  style,
  data,
}: ListChildComponentProps<SessionRowData>) {
  const session = data.sortedSessions[index];
  if (!session) return null;
  return (
    <div style={style}>
      <SessionLine session={session} data={data} />
    </div>
  );
});

/** Sessions from CoApis backend include extra fields beyond the runtime UI type */
export interface ExtendedChatSession extends IAgentScopeRuntimeWebUISession {
  realId?: string;
  sessionId?: string;
  userId?: string;
  channel?: string;
  createdAt?: string | null;
  updatedAt?: string | null;
  meta?: Record<string, unknown>;
  status?: ChatStatus;
  generating?: boolean;
  pinned?: boolean;
}

interface ChatSessionDropdownProps {
  /** Whether the dropdown is visible（sidebar 变体常驻，可省略） */
  open?: boolean;
  /** Callback to close the dropdown（sidebar 变体可省略） */
  onClose?: () => void;
  /** Search keyword to filter sessions */
  searchKeyword?: string;
  /** Show search input */
  showSearch?: boolean;
  /** Callback when search keyword changes */
  onSearchChange?: (keyword: string) => void;
  /** 选择模式：提供后点击会话不跳转，而是回调（M4 历史会话引用芯片） */
  onSelect?: (session: { id: string; name: string }) => void;
  /** 最大高度（px）：调用方按输入框位置测量传入，避免盖住输入框/超出显示区 */
  maxHeight?: number;
  /**
   * 呈现形态（批次 D1）：
   *  - "overlay"（默认）：顶栏触发的浮层面板（历史行为，含标题栏/关闭按钮）
   *  - "sidebar"：嵌在固定左栏里 —— 常驻、无标题栏/关闭按钮、列表不虚拟化
   *    （当前会话要在自己节点下方内嵌资源面板，虚拟化做不到变高行）
   */
  variant?: "overlay" | "sidebar";
  /** 左栏形态：给指定会话（通常=当前会话）在其行下方追加内容（会话资源）。
   *  第二参数是后端 chat id（资源台账按它取数），组件自己算，调用方不必关心。 */
  renderItemExtra?: (
    session: ExtendedChatSession,
    backendId: string | null,
  ) => React.ReactNode;
  /** 左栏形态判定「当前会话」用：页面层的 chatId（后端 UUID）。
   *  左栏挂在 ChatAnywhere provider 之外，useChatAnywhereSessionsState() 在这里
   *  只能拿到默认空值——靠它匹配，当前会话的高亮和行下方内容都会恒失效。 */
  currentBackendId?: string | null;
  /** 受控展开态（侧栏常驻展开）。 */
  onOpenChange?: (open: boolean) => void;
  /** 台账写入后自增：透传给行下方的资源面板，让它重新取数。 */
  refreshKey?: number;
  /**
   * 交互模式（overlay 变体）："select" 点击即选中并收起；"manage" 点击进管理页。
   * 侧栏变体不传，走 onSelect/onSelectSession。
   */
  mode?: "select" | "manage";
  /** 移动端全屏态：选中后要收起全屏面板。 */
  isMobile?: boolean;
}

// 左栏资源面板的展开态：caret 落在「当前会话」那一行。三态：
//   具体 id —— 展开的那个会话（面板只挂在当前会话行下面，即当前会话）。
//   null    —— 用户在本页显式点 caret 收起；尊重到离开这一页为止。
//   哨兵串  —— EXPAND_AUTO：从没表过态，交给下面的 effect 落位。
// 用户拍板（2026-11-21）：**选中的会话（当前会话）默认展开**。上一版把
// 「用户显式收起过」写进 sessionStorage，刷新后当前会话仍然保持收起，与要求
// 相反；面板本来就只跟随当前会话，没有需要跨刷新保存的状态 —— 手动收起只对
// 这一页生效。空会话不用特判：面板没资源时自己 return null，不占位。
const EXPAND_AUTO = "__auto__";

const getBackendId = (session: ExtendedChatSession): string | null => {
  if (session.realId) return session.realId;
  const id = session.id;
  if (!/^\d+$/.test(id)) return id;
  return null;
};

const ChatSessionDropdown: React.FC<ChatSessionDropdownProps> = (props) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  /**
   * 当前智能体身份。订阅它是因为左栏拉不拉得到数据全看它：sessionApi 取的是
   * agentStore 里的 selectedAgent，而首屏那一刻它常常还没落地（首登要过
   * listAgents 兜底）。不订阅，effect 就永远不会因为"身份到了"而重跑——左栏
   * 会一直空着，直到用户手动刷新，看起来就是"刷新很慢"。
   */
  const selectedAgent = useAgentStore((s) => s.selectedAgent);
  const { currentSessionId, setCurrentSessionId, setSessions } =
    useChatAnywhereSessionsState();

  // Local session list — bypass library's stale context state
  const [localSessions, setLocalSessions] = useState<ExtendedChatSession[]>([]);

  /** Create a new session and close the dropdown */
  const handleCreateSession = useCallback(async () => {
    try {
      await sessionApi.createSession({ name: "" });
      // Refresh the session list so the new chat appears immediately
      const list = await sessionApi.getSessionList();
      setLocalSessions(list as unknown as ExtendedChatSession[]);
      setSessions(list);
    } catch (err) {
      console.error("[NewChat] Failed:", err);
    }
    props.onClose?.();
  }, [props.onClose, setSessions]);

  /** ID of the session currently being renamed */
  const [editingSessionId, setEditingSessionId] = useState<string | null>(null);
  /** Current value of the rename input */
  const [editValue, setEditValue] = useState("");

  /** Whether the session list is being fetched (default true because destroyOnClose re-mounts) */
  const [listLoading, setListLoading] = useState(true);

  /** Height of the virtual list container — fixed value since ResizeObserver
   *  doesn't reliably fire inside Popover portals */
  const [listHeight, setListHeight] = useState(360);

  // ── 左栏分页（B5）─────────────────────────────────────────────────
  // 原先每次打开都 getSessionList() 全量拉 100 条，左栏一打开就要等整包数据 ——
  // 这是「加载会话列表非常慢」的第一根因。现在首屏只要 20 条，触底再要下一页。
  const [hasMore, setHasMore] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  /** 后端返回的总条数：分页文案与「是否还有下一页」都看它。 */
  const [total, setTotal] = useState(0);
  /**
   * 下一页的 offset。用 ref 免得闭包读到旧长度。
   *
   * 按「请求的页大小」前进，不按「已合并的条数」：后端一页会丢掉打不开的
   * 会话（快照缺失/越权），返回行数可以少于 limit。拿合并后的长度当
   * offset，下一页会落回同一批行，去重后长度不变——点"加载更多"永远拉不出
   * 新东西，看起来就是卡住。
   */
  const offsetRef = useRef(0);

  /**
   * 展开位：null = 收起，字符串 = 展开的那个会话 id。
   * 用户拍板（2026-11-21）：**当前会话默认展开** —— 初值恒为 AUTO，不再从
   * sessionStorage 恢复「我收起过」，刷新 / 重进都跟随当前会话展开。
   */
  const [expandedId, setExpandedId] = useState<string | null>(EXPAND_AUTO);

  /**
   * 展开位切换。入参是**后端 id**（不是前端 chatId）：展开态、资源面板、
   * 高亮判定全部按后端 UUID 记账，传前端 id 会让面板挂在错误的行下
   * （v17 · F1 实测：caret 点下去塞的是 `session.id`，判定必然错位）。
   */
  const handleToggleExpand = useCallback((backendId: string | null) => {
    if (!backendId) return;
    setExpandedId((prev) => (prev === backendId ? null : backendId));
  }, []);

  /**
   * 当前会话变化（新建 / 切换 / 删除后回退）时，展开位跟到当前会话。
   *
   * v17 · F1：只在**会话真的换了**时跟随，同一会话内不抢用户手动收起的
   * 选择——旧写法每次 currentBackendId 变化（含列表刷新带来的同一 id 重渲染）
   * 都无条件 setExpandedId，用户点了收起下一秒又被撑开。
   */
  const lastCurrentRef = useRef<string | null>(props.currentBackendId ?? null);
  useEffect(() => {
    if (props.variant !== "sidebar") return;
    const bid = props.currentBackendId ?? null;
    if (!bid) return; // 新建会话暂挂前端临时 id：等后端 id 落地再跟随
    if (bid === lastCurrentRef.current) return;
    lastCurrentRef.current = bid;
    // v23（2026-11-09 拍板）：切会话 / 新建仍自动展开（原有行为保留）。展开位
    // 跟过去即清除收起哨兵——收起只作用于当时那个会话，不波及后续会话。
    setExpandedId(bid);
  }, [props.variant, props.currentBackendId]);

  // 「当前会话默认展开」落位（v28 拍板）：侧栏一挂载、拿到当前会话的后端
  // id 就展开。不再用 `localSessions.some` 卡 —— 当前会话可能是从搜索或收藏
  // 里翻出来的、不在已加载的那一页上，那时反而更该展开；而空会话渲染不出
  // 东西（面板没资源时自己 return null），不存在"展开出一个空面板"。
  useEffect(() => {
    if (props.variant !== "sidebar") return;
    if (expandedId !== EXPAND_AUTO) return;
    const bid = props.currentBackendId ?? null;
    if (!bid) return;
    setExpandedId(bid);
  }, [expandedId, props.variant, props.currentBackendId]);
  const observerRef = useRef<ResizeObserver | null>(null);

  /** Callback ref: attach a ResizeObserver whenever the wrapper DOM node appears */
  const listWrapperRef = useCallback((node: HTMLDivElement | null) => {
    // Cleanup previous observer
    if (observerRef.current) {
      observerRef.current.disconnect();
      observerRef.current = null;
    }

    if (!node) return;

    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const height = entry.contentRect.height;
        if (height > 100) {
          setListHeight(height);
        }
      }
    });

    observer.observe(node);
    observerRef.current = observer;

    // Measure immediately in case layout is already stable
    const initialHeight = node.clientHeight;
    if (initialHeight > 100) {
      setListHeight(initialHeight);
    }
  }, []);

  /** Shared context menu — only one instance instead of one per item */
  const sharedContextMenu = useContextMenu();
  const [contextMenuSessionId, setContextMenuSessionId] = useState<
    string | null
  >(null);

  /** Sessions sorted by pinned first, then by updatedAt descending */
  const sortedSessions = useMemo(() => {
    const sessions = [...localSessions].sort((a, b) => {
      const extA = a as ExtendedChatSession;
      const extB = b as ExtendedChatSession;

      if (extA.pinned && !extB.pinned) return -1;
      if (!extA.pinned && extB.pinned) return 1;

      const aTime = (extA as any).updatedAt || extA.createdAt;
      const bTime = (extB as any).updatedAt || extB.createdAt;
      if (aTime && bTime) return bTime.localeCompare(aTime);
      if (aTime) return -1;
      if (bTime) return 1;
      return 0;
    });

    // 根据搜索关键词过滤
    if (props.searchKeyword) {
      const keyword = props.searchKeyword.toLowerCase();
      return sessions.filter((s) => s.name?.toLowerCase().includes(keyword));
    }

    return sessions;
  }, [localSessions, props.searchKeyword]);

  /** 把一页并进已有列表：按 id 去重，保持已加载顺序。 */
  const mergePages = useCallback(
    (prev: ExtendedChatSession[], incoming: ExtendedChatSession[]) => {
      const seen = new Set(prev.map((s) => s.id));
      const extra = incoming.filter((s) => s.id && !seen.has(s.id));
      return extra.length ? [...prev, ...extra] : prev;
    },
    [],
  );

  /**
   * 渲染同步用的镜像 ref：订阅回调里要读最新的列表与当前会话，不能靠闭包
   * 里的旧值（订阅 effect 只跑一次，闭包会永远停在挂载那一刻）。
   */
  const localSessionsRef = useRef<ExtendedChatSession[]>([]);
  useEffect(() => {
    localSessionsRef.current = localSessions;
  }, [localSessions]);
  const currentBackendIdRef = useRef<string | null>(
    props.currentBackendId ?? null,
  );
  useEffect(() => {
    currentBackendIdRef.current = props.currentBackendId ?? null;
  }, [props.currentBackendId]);

  /**
   * v25（2026-11-10）：后端会话列表一变，左栏立刻同步。
   *
   * 治的是「新建会话后 caret 整枚消失」：新建走的是聊天页那条链
   * （sessionApi.createSession → 通知 → 路由跳到 /chat/<新uuid>），左栏这份
   * 列表是自己分页拉的，没人叫它重取 → 列表里没有新会话那一行，而 caret 只挂
   * 「当前会话那一行」，行都不在，caret 就恒为 0，会话资源下拉点不开。
   *
   * 同步只做两件窄事，**不整表替换**：
   *  1. 当前会话那一行不在列表里 → 补到最前（caret 挂得上、页脚 total +1）；
   *  2. 已加载窗口内的行 → 同步名称/置顶/生成中/时间（改名、自动改名、生成完成）。
   * 整表替换会把分页打废：offset 按页推进，一次塞进 100 条后「加载更多」去重
   * 完长度不变，看起来就是卡住 —— 那是 B5 明确要躲的坑。
   */
  useEffect(() => {
    if (props.variant !== "sidebar") return;
    return sessionApi.addSessionListListener((sessions) => {
      const incoming = sessions as unknown as ExtendedChatSession[];
      const prev = localSessionsRef.current;
      if (prev.length === 0) return; // 首屏归 loadSessions 管，这里不抢
      const want = currentBackendIdRef.current;
      let changed = false;
      const next = prev.map((row) => {
        const b = getBackendId(row);
        if (!b) return row;
        const fresh = incoming.find((x) => getBackendId(x) === b);
        if (!fresh) return row;
        if (
          row.name === fresh.name &&
          row.pinned === fresh.pinned &&
          row.generating === fresh.generating &&
          row.updatedAt === fresh.updatedAt
        ) {
          return row;
        }
        changed = true;
        return {
          ...row,
          name: fresh.name,
          pinned: fresh.pinned,
          generating: fresh.generating,
          updatedAt: fresh.updatedAt,
        };
      });
      let added = 0;
      if (want && !next.some((row) => getBackendId(row) === want)) {
        const fresh = incoming.find((x) => getBackendId(x) === want);
        if (fresh) {
          next.unshift(fresh);
          added = 1;
        }
      }
      if (!changed && !added) return;
      localSessionsRef.current = next;
      setLocalSessions(next);
      setSessions(next as never);
      if (added) setTotal((t) => t + 1);
    });
  }, [props.variant, setSessions]);
  /**
   * v30（2026-12-16）：保证当前会话那一行出现在左栏 —— 分页补位。
   *
   * B5 分页首屏只拉 PAGE_SIZE 条；进入/刷新一个不在首屏的旧会话时，左栏没有
   * 那一行 → 当前高亮会话根本看不见。v25 的补位只在"列表变更事件"触发且跳过
   * 首屏，覆盖不到刷新/URL 直接进入。这里做一次性补位：首屏加载完后，若当前
   * 会话不在已加载列表里，用 getSessionList() 全量取回补上那一行（sortedSessions
   * 会按时间重排）。只在"不在列表"时触发，正常情况不会去拉全量。
   */
  const ensuredBidRef = useRef<string | null>(null);
  const listRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (props.variant !== "sidebar") return;
    const bid = props.currentBackendId;
    if (!bid || listLoading) return;
    if (ensuredBidRef.current === bid) return;
    if (localSessionsRef.current.some((r) => getBackendId(r) === bid)) {
      ensuredBidRef.current = bid;
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const full = (await sessionApi.getSessionList()) as unknown as
          ExtendedChatSession[];
        if (cancelled) return;
        const target = full.find((x) => getBackendId(x) === bid);
        if (!target) return;
        ensuredBidRef.current = bid;
        setLocalSessions((prev) =>
          prev.some((r) => getBackendId(r) === bid) ? prev : [...prev, target],
        );
      } catch {
        /* 补位失败不阻塞主列表，用户仍可用搜索框找到会话 */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [props.variant, props.currentBackendId, listLoading, setLocalSessions]);

  /**
   * v30：切到某会话后自动把左栏滚到那一行（block:nearest 最小滚动，且每个会话
   * 只滚一次，不干扰用户手动滚动）。依赖 SessionLine 行上新加的 data-backend-id。
   */
  const lastScrollBidRef = useRef<string | null>(null);
  useEffect(() => {
    if (props.variant !== "sidebar") return;
    const bid = props.currentBackendId;
    if (!bid || bid === lastScrollBidRef.current) return;
    const el = listRef.current?.querySelector(`[data-backend-id="${bid}"]`);
    if (el) {
      el.scrollIntoView({ block: "nearest" });
      lastScrollBidRef.current = bid;
    }
  }, [props.currentBackendId, localSessions, props.variant]);


  /** 拉一页会话。append=false 首屏/刷新（整表替换）；true 触底追加。 */
  const loadSessions = useCallback(
    async (opts?: { append?: boolean }) => {
      const append = opts?.append === true;
      const offset = append ? offsetRef.current : 0;
      if (append) setLoadingMore(true);
      else setListLoading(true);
      try {
        const page = await sessionApi.getSessionListPage(offset, PAGE_SIZE);
        const mapped = page.sessions as unknown as ExtendedChatSession[];
        setLocalSessions((prev) => {
          const next = append ? mergePages(prev, mapped) : mapped;
          offsetRef.current = offset + PAGE_SIZE;
          return next;
        });
        setSessions(mapped as never);
        setTotal(page.total);
        setHasMore(page.hasMore);
      } catch (err) {
        console.error(`[ChatSessionDropdown] load failed:`, err);
      } finally {
        setListLoading(false);
        setLoadingMore(false);
      }
    },
    [mergePages, setSessions],
  );

  /**
   * 首屏/刷新：挂载、切 agent、下拉重新打开时都要拿到最新的第一页。
   *
   * selectedAgent 必须在依赖里——左栏取数据靠的就是它，而首屏那一刻它常常还没
   * 落地（首登要过 listAgents 兜底）。不订阅，effect 不会因为"身份到了"重跑，
   * 左栏就一直空着，看起来就是"刷新很慢"。
   */
  useEffect(() => {
    if (props.variant === "sidebar" || props.open) {
      loadSessions();
    }
  }, [
    props.variant,
    props.open,
    props.refreshKey,
    selectedAgent,
    loadSessions,
  ]);

  /** 滚动触底（距底 80px）加载下一页。 */
  const handleListScroll = useCallback(
    (e: React.UIEvent<HTMLDivElement>) => {
      if (
        props.variant !== "sidebar" ||
        !hasMore ||
        loadingMore ||
        listLoading
      ) {
        return;
      }
      const el = e.currentTarget;
      if (el.scrollHeight - el.scrollTop - el.clientHeight < 80) {
        loadSessions({ append: true });
      }
    },
    [props.variant, hasMore, loadingMore, listLoading, loadSessions],
  );

  /** Navigate to a session and close the dropdown (or select it in select mode) */
  const handleSessionClick = useCallback(
    (sessionId: string) => {
      // 入参是前端 chatId，行数据在 sessions 里；展开态/资源面板按后端 UUID 记账，
      // 所以要先从行上取 backendId，不能拿前端 id 去拼路由。
      const session = localSessions.find(
        (s) => (s as ExtendedChatSession).id === sessionId,
      );
      const backendId = session ? getBackendId(session) : null;
      navigate(
        backendId
          ? `/chat/${encodeURIComponent(backendId)}`
          : `/chat/${encodeURIComponent(sessionId)}`,
      );
      // 左栏形态：点一行就把资源下拉展开到这一行；再点已展开那行则收起。
      if (props.variant === "sidebar") {
        const expandKey = backendId ?? sessionId;
        setExpandedId((prev) => (prev === expandKey ? null : expandKey));
      }
      if (props.mode === "select" && props.onSelect) {
        props.onSelect({
          id: sessionId,
          name: (session as ExtendedChatSession)?.name ?? "",
        });
      }
      // Close dropdown on mobile after selection
      if (props.isMobile) {
        props.onOpenChange?.(false);
      }
    },
    [
      navigate,
      props.mode,
      props.onSelect,
      props.isMobile,
      props.onOpenChange,
      props.variant,
    ],
  );

  /** Start editing a session name */
  const handleEditStart = useCallback(
    (sessionId: string, currentName: string) => {
      setEditingSessionId(sessionId);
      setEditValue(currentName);
    },
    [],
  );

  /** Cancel editing */
  const handleEditCancel = useCallback(() => {
    setEditingSessionId(null);
    setEditValue("");
  }, []);

  /** Submit rename */
  const handleEditSubmit = useCallback(async () => {
    if (!editingSessionId || !editValue.trim()) {
      handleEditCancel();
      return;
    }

    const session = localSessions.find((s) => s.id === editingSessionId) as
      | ExtendedChatSession
      | undefined;
    const backendId = session ? getBackendId(session) : null;

    if (backendId) {
      try {
        await chatApi.updateChat(backendId, { name: editValue.trim() });
      } catch {
        // Silently fail — will sync on next list load
      }
    }

    // 同上：改名后左栏读的是 localSessions，两边都要落
    const nextRenamed = localSessions.map((s) =>
      s.id === editingSessionId ? { ...s, name: editValue.trim() } : s,
    );
    setLocalSessions(nextRenamed);
    setSessions(nextRenamed);

    handleEditCancel();
  }, [
    editingSessionId,
    editValue,
    localSessions,
    setSessions,
    handleEditCancel,
  ]);

  /** Delete a session */
  const handleDelete = useCallback(
    async (sessionId: string) => {
      const session = localSessions.find((s) => s.id === sessionId) as
        | ExtendedChatSession
        | undefined;
      const backendId = session ? getBackendId(session) : null;

      if (backendId) {
        try {
          await chatApi.deleteChat(backendId);
        } catch {
          // Silently fail
        }
      }

      const filtered = localSessions.filter((s) => s.id !== sessionId);
      setLocalSessions(filtered);
      setSessions(filtered);
      // 页脚显示的是后端 total，删完不回落就会一直显示"共 250 条"
      setTotal((prev) => Math.max(0, prev - 1));

      if (sessionId === currentSessionId) {
        setCurrentSessionId(undefined);
      }
    },
    [localSessions, currentSessionId, setCurrentSessionId, setSessions],
  );

  /** Toggle pin status */
  const handlePinToggle = useCallback(
    async (sessionId: string) => {
      const session = localSessions.find((s) => s.id === sessionId) as
        | ExtendedChatSession
        | undefined;
      const backendId = session ? getBackendId(session) : null;
      const currentPinned = session?.pinned ?? false;

      if (backendId) {
        try {
          await chatApi.updateChat(backendId, { pinned: !currentPinned });
        } catch {
          // Silently fail
        }
      }

      // 左栏渲染的是 localSessions，只写 context 的话点完置顶界面不动
      const nextPinned = localSessions.map((s) =>
        s.id === sessionId ? { ...s, pinned: !currentPinned } : s,
      );
      setLocalSessions(nextPinned);
      setSessions(nextPinned);
    },
    [localSessions, setSessions],
  );

  /** Context menu for session items */
  const handleItemContextMenu = useCallback(
    (sessionId: string, event: React.MouseEvent) => {
      event.preventDefault();
      setContextMenuSessionId(sessionId);
      sharedContextMenu.show(event);
    },
    [sharedContextMenu],
  );

  /** Context menu items */
  const contextMenuItems: ContextMenuItem[] = useMemo(() => {
    if (!contextMenuSessionId) return [];

    const session = localSessions.find((s) => s.id === contextMenuSessionId) as
      | ExtendedChatSession
      | undefined;
    const pinned = session?.pinned ?? false;

    return [
      {
        key: "rename",
        label: t("chat.rename"),
        onClick: () => {
          const name = session?.name || "New Chat";
          handleEditStart(contextMenuSessionId, name);
        },
      },
      {
        key: "pin",
        label: pinned ? t("chat.unpin") : t("chat.pin"),
        onClick: () => handlePinToggle(contextMenuSessionId),
      },
      {
        key: "delete",
        label: t("chat.delete"),
        danger: true,
        onClick: () => handleDelete(contextMenuSessionId),
      },
    ];
  }, [
    contextMenuSessionId,
    localSessions,
    t,
    handleEditStart,
    handlePinToggle,
    handleDelete,
  ]);

  const isSidebar = props.variant === "sidebar";

  const rowHandlers = {
    sortedSessions,
    currentSessionId,
    currentBackendId: props.currentBackendId,
    editingSessionId,
    editValue,
    t,
    handleSessionClick,
    handleEditStart,
    handleDelete,
    handlePinToggle,
    handleEditChange: setEditValue,
    handleEditSubmit,
    handleEditCancel,
    handleItemContextMenu,
    // 批次 B2：caret 在标题行，展开态与切换回调要一起下去
    expandedId,
    onToggleExpand: handleToggleExpand,
  };

  return (
    <div
      className={
        isSidebar
          ? `${styles.dropdownContainer} ${styles.sidebarContainer}`
          : styles.dropdownContainer
      }
      style={props.maxHeight ? { maxHeight: props.maxHeight } : undefined}
    >
      {/* Header bar（浮层形态才有；左栏是常驻面板，不需要「关闭」） */}
      {!isSidebar && (
        <div className={styles.header}>
          <div className={styles.headerLeft}>
            <span className={styles.headerTitle}>{t("chat.allChats")}</span>
          </div>
          <div className={styles.headerRight}>
            <IconButton
              bordered={false}
              icon={<SparkOperateRightLine />}
              onClick={props.onClose}
            />
          </div>
        </div>
      )}

      {/* Create new chat button */}
      <div className={styles.createSection}>
        <div className={styles.createButton} onClick={handleCreateSession}>
          {t("chat.createNewChat")}
        </div>
      </div>

      {/* Search box */}
      {props.showSearch && (
        <div style={{ padding: "0 16px 12px" }}>
          <Input.Search
            placeholder={t("chat.searchHistory", "搜索聊天历史...")}
            allowClear
            value={props.searchKeyword}
            onChange={(e) => props.onSearchChange?.(e.target.value)}
          />
        </div>
      )}

      {/* Session list */}
      {/* B5: onScroll 必须挂在真正会滚动的容器上。
          .listWrapper 是 overflow:hidden（只作浮层定位上下文，永不滚动），
          左栏的滚动容器是内层 .list —— 挂错地方 = 分页永不触发。 */}
      <div className={styles.listWrapper} ref={listWrapperRef}>
        <div className={styles.topGradient} />
        {listLoading && sortedSessions.length === 0 ? (
          /* F2-3：首屏取数中的骨架屏。整块列表换成居中 Spin 时，「加载中」和
             「今天没有会话」长得一样——用户读到的就是"刷新很慢/没有会话"。 */
          <div className={styles.skeletonList} aria-busy="true">
            {Array.from({ length: 5 }).map((_, i) => (
              <div className={styles.skeletonRow} key={i}>
                <span className={styles.skeletonDot} />
                <span
                  className={styles.skeletonBar}
                  style={{ width: `${62 - i * 8}%` }}
                />
              </div>
            ))}
          </div>
        ) : (
          <>
            {/* Background loading — only while a page is actually being
                fetched. Gating on `loadingMore` keeps the spinner from
                sitting in the list permanently whenever content overflows. */}
            {sortedSessions.length * ITEM_HEIGHT > listHeight &&
              loadingMore && (
                <div className={styles.virtualListBackground}>
                  <Spin size="small" />
                </div>
              )}
            {isSidebar ? (
              /* 左栏形态：普通滚动列表。当前会话要在自己节点下方内嵌资源
                 面板（变高行），虚拟化定高列表做不到，所以这里不虚拟化。 */
              <div className={styles.list} onScroll={handleListScroll} ref={listRef}>
                {sortedSessions.map((session) => (
                  <SessionLine
                    key={session.id}
                    session={session}
                    data={rowHandlers}
                    extra={
                      // v17 · F1：资源面板只挂在「caret 那一行」= 当前会话行，
                      // 判定统一走后端 id。旧写法是
                      //   `expandedId ? session.id===expandedId : isCurrentSession(session)`
                      // ——收起时回落到"当前会话"，面板照样挂着 = 根本收不起来；
                      // 展开时又拿前端 id 比后端 id，两把尺子必然错位。
                      props.renderItemExtra &&
                      expandedId &&
                      expandedId === props.currentBackendId &&
                      getBackendId(session) === expandedId
                        ? props.renderItemExtra(session, expandedId)
                        : null
                    }
                  />
                ))}
                {loadingMore && (
                  <div className={styles.pageFooter}>
                    <Spin size="small" />
                    <span>{t("chat.loadingMore", "加载中…")}</span>
                  </div>
                )}
                {!loadingMore && sortedSessions.length > 0 && (
                  <div className={styles.pageFooter}>
                    {hasMore ? (
                      <>
                        <button
                          type="button"
                          className={styles.loadMoreBtn}
                          onClick={() => loadSessions({ append: true })}
                        >
                          {t("chat.loadMore", "加载更多")}
                        </button>
                        <span className={styles.pageCount}>
                          {`${sortedSessions.length}/${total}`}
                        </span>
                      </>
                    ) : (
                      t("chat.allLoaded", `已加载全部会话（${total}）`)
                    )}
                  </div>
                )}
              </div>
            ) : (
              <FixedSizeList
                height={listHeight}
                width="100%"
                itemCount={sortedSessions.length}
                itemSize={ITEM_HEIGHT}
                overscanCount={20}
                itemData={rowHandlers}
                className={styles.list}
              >
                {SessionRow}
              </FixedSizeList>
            )}
          </>
        )}
        {/* 空态必须说人话。左栏曾经整块空白：后端把打不开的行丢掉、前端把
            页脚藏起来，两条叠起来用户读到的就是「我的会话全没了」。骨架屏
            只覆盖取数中，取数回来是 0 行时必须留下可读的解释。 */}
        {!listLoading && sortedSessions.length === 0 && (
          <div className={styles.emptyList}>
            <span className={styles.emptyListIcon} aria-hidden>
              💬
            </span>
            <span className={styles.emptyListText}>
              {t("chat.emptyList", "当前智能体还没有会话")}
            </span>
            <span className={styles.emptyListHint}>
              {t(
                "chat.emptyListHint",
                "发一条消息就会出现在这里；切换智能体看各自的会话",
              )}
            </span>
          </div>
        )}
        <div className={styles.bottomGradient} />
      </div>

      {/* Shared context menu — single instance for all session items */}
      <ContextMenu
        visible={sharedContextMenu.visible}
        x={sharedContextMenu.x}
        y={sharedContextMenu.y}
        items={contextMenuItems}
        onClose={() => {
          sharedContextMenu.hide();
          setContextMenuSessionId(null);
        }}
      />
    </div>
  );
};

export default ChatSessionDropdown;
