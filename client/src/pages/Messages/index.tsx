import { useState, useEffect } from "react";
import { useNavigate } from "react-router-dom";
import { Button, Layout, Select, Space, Spin, message as antdMessage } from "antd";
import MessageStatisticsPanel from "./components/MessageStatisticsPanel";
import CategoryStatisticsPanel from "./components/CategoryStatisticsPanel";
import MessageListTable from "./components/MessageListTable";
import type { MessageStats } from "./components/MessageStatisticsPanel";
import type { CategoryStats } from "./components/CategoryStatisticsPanel";
import type { MessageItem } from "./components/MessageListTable";
import { messageService } from "@/api/modules/message";

const { Content } = Layout;

// 冻结词表 → 中文展示（与后端 foundation/message_bus.py 词表、
// MessageDetailPage 的映射同源；扩词表时两处同步各加一行）
const BUSINESS_TYPE_LABELS: Record<string, string> = {
  approval_request: "审批请求",
  ai_agent_task: "智能体任务",
  system_notification: "系统通知",
  callback_notification: "回调通知",
  external_system_status: "外部系统状态",
  general: "综合",
};

const STATUS_LABELS: Record<string, string> = {
  pending_approval: "待审批",
  processing: "处理中",
  callback_pending: "回调待处理",
  callback_success: "回调成功",
  completed: "已完成",
  rejected: "已拒绝",
  failed: "失败",
  pending: "待处理",
};

export default function MessagesPage() {
  const navigate = useNavigate();
  const [stats, setStats] = useState<MessageStats | null>(null);
  const [categories, setCategories] = useState<CategoryStats[]>([]);
  const [messages, setMessages] = useState<MessageItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [loading, setLoading] = useState(false);
  // P52/T6：三个筛选条件真正生效（此前分类点击与筛选参数都是占位）
  const [businessType, setBusinessType] = useState<string | undefined>(undefined);
  const [workflowStatus, setWorkflowStatus] = useState<string | undefined>(undefined);
  const [isRead, setIsRead] = useState<boolean | undefined>(undefined);

  // Load statistics
  useEffect(() => {
    loadStats();
    loadCategories();
  }, []);

  const loadStats = async () => {
    try {
      const data = await messageService.getStats();
      setStats({
        total_messages: data.total_received,
        unread_messages: data.unread_count,
        today_new_messages: data.today_new,
        processed_messages: data.processing_pending,
      });
    } catch (error) {
      console.error("Failed to load stats:", error);
    }
  };

  const loadCategories = async () => {
    try {
      const data = await messageService.getCategoryStats();
      const categoryStats: CategoryStats[] = data.map((item) => ({
        category_name: item.category,
        unread_count: item.count,
        read_count: 0,
      }));
      setCategories(categoryStats);
    } catch (error) {
      console.error("Failed to load categories:", error);
    }
  };

  const loadMessages = async () => {
    setLoading(true);
    try {
      const response = await messageService.getList({
        business_type: businessType,
        workflow_status: workflowStatus,
        is_read: isRead,
        page,
        size: pageSize,
      });
      setMessages(response.items.map((item) => ({
        id: item.id,
        title: item.title,
        content: item.summary,
        channel: item.business_type,
        priority: item.priority,
        status: item.is_read ? 'read' : 'unread',
        created_at: item.created_at,
      })));
      setTotal(response.total);
    } catch (error) {
      console.error("Failed to load messages:", error);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadMessages();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, pageSize, businessType, workflowStatus, isRead]);

  const handlePageChange = (newPage: number, newPageSize: number) => {
    setPage(newPage);
    setPageSize(newPageSize);
  };

  // P52/T6：点分类卡片 = 按该业务类型筛选，再点同一次取消筛选
  const handleCategoryClick = (categoryName: string) => {
    setBusinessType((prev) => (prev === categoryName ? undefined : categoryName));
    setPage(1);
  };

  // P52/T5：全部已读——完成后刷新列表、统计与分类卡
  const handleMarkAllRead = async () => {
    try {
      const res = await messageService.markAllAsRead();
      antdMessage.success(
        res.marked > 0 ? `已将 ${res.marked} 条消息标为已读` : "没有未读消息"
      );
      loadStats();
      loadCategories();
      loadMessages();
    } catch {
      antdMessage.error("全部已读操作失败，请稍后重试");
    }
  };

  const handleMessageClick = (messageId: string) => {
    // 2026-12-22 W3：进入详情页（/messages/:id），详情内可「前往现场」跳转
    navigate(`/messages/${messageId}`);
  };

  return (
    <Layout style={{ minHeight: "100vh" }}>
      <Content style={{ padding: 24, background: "#f0f2f5" }}>
        {loading && !stats ? (
          <Spin size="large" style={{ display: "block", margin: "100px auto" }} />
        ) : (
          <>
            {/* 统计面板 */}
            {stats && <MessageStatisticsPanel stats={stats} />}
            
            {/* 分类统计（点击卡片筛选列表） */}
            <CategoryStatisticsPanel 
              categories={categories} 
              onCategoryClick={handleCategoryClick}
            />

            {/* P52/T6+T5：筛选工具栏 + 全部已读 */}
            <Space wrap style={{ marginBottom: 16 }}>
              <Select
                allowClear
                placeholder="业务类型"
                style={{ minWidth: 150 }}
                value={businessType}
                onChange={(v) => { setBusinessType(v); setPage(1); }}
                options={categories.map((c) => ({
                  value: c.category_name,
                  label: BUSINESS_TYPE_LABELS[c.category_name] || c.category_name,
                }))}
              />
              <Select
                allowClear
                placeholder="流程状态"
                style={{ minWidth: 130 }}
                value={workflowStatus}
                onChange={(v) => { setWorkflowStatus(v); setPage(1); }}
                options={Object.entries(STATUS_LABELS).map(([value, label]) => ({ value, label }))}
              />
              <Select
                allowClear
                placeholder="读取状态"
                style={{ minWidth: 100 }}
                value={isRead}
                onChange={(v) => { setIsRead(v); setPage(1); }}
                options={[
                  { value: false, label: "未读" },
                  { value: true, label: "已读" },
                ]}
              />
              <Button onClick={handleMarkAllRead}>全部已读</Button>
            </Space>

            {/* 消息列表 */}
            <MessageListTable
              messages={messages}
              total={total}
              page={page}
              pageSize={pageSize}
              loading={loading}
              onRowClick={handleMessageClick}
              onPageChange={handlePageChange}
            />
          </>
        )}
      </Content>
    </Layout>
  );
}