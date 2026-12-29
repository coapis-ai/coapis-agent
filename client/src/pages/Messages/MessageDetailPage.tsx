import { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Button,
  Card,
  Descriptions,
  Popconfirm,
  Result,
  Space,
  Spin,
  Tag,
  Timeline,
  Typography,
  message as antdMessage,
} from "antd";
import { ArrowLeftOutlined, DeleteOutlined, LinkOutlined } from "@ant-design/icons";
import { messageService } from "@/api/modules/message";
import type { MessageDetail } from "@/api/types/message";

const { Title, Paragraph, Text } = Typography;

/**
 * 消息详情页（/messages/:id）—— 消息中心「快捷进入」的落点。
 *
 * 消息中心是独立模块：本页只读消息自己的数据 + 时间线，靠 source_type /
 * source_ref 锚点渲染「前往现场」跳转，绝不反向调用任何业务功能的接口。
 * 进入详情即标记已读（顶栏铃铛角标随下一次轮询追上）。
 */

// 冻结词表 → 中文展示（与后端 foundation/message_bus.py 词表、企业版模型注释同步）
const BUSINESS_TYPE_LABELS: Record<string, string> = {
  approval_request: "审批请求",
  ai_agent_task: "智能体任务",
  system_notification: "系统通知",
  callback_notification: "回调通知",
  external_system_status: "外部系统状态",
  general: "综合",
};

const STATUS_META: Record<string, { text: string; color: string }> = {
  pending_approval: { text: "待审批", color: "orange" },
  processing: { text: "处理中", color: "blue" },
  callback_pending: { text: "回调待处理", color: "orange" },
  callback_success: { text: "回调成功", color: "green" },
  completed: { text: "已完成", color: "green" },
  rejected: { text: "已拒绝", color: "red" },
  failed: { text: "失败", color: "red" },
  pending: { text: "待处理", color: "orange" },
};

const PRIORITY_META: Record<string, { text: string; color: string }> = {
  high: { text: "高优先级", color: "red" },
  medium: { text: "中优先级", color: "orange" },
  low: { text: "低优先级", color: "default" },
};

/**
 * 「前往现场」跳转映射：source_type → 路由。
 * 未知类型或锚点缺失 → 不渲染按钮（宁缺毋死链）。新增业务类型时
 * 后端词表 + 这里各加一行即可，消息中心本体零改动。
 */
function buildSceneLink(
  sourceType: string,
  sourceRef?: string | null,
): { path: string; label: string } | null {
  const ref = (sourceRef || "").trim();
  switch (sourceType) {
    case "approval":
    case "channel_send":
      // 会话锚点 → 直达事情发生的会话（/chat/<session_id> 深链由
      // ChatSessionInitializer 支持，聊天页会自动选中该会话）
      return ref
        ? { path: `/chat/${encodeURIComponent(ref)}`, label: "前往会话现场" }
        : null;
    case "cron":
      return { path: "/cron-jobs", label: "前往定时任务" };
    case "backup":
      return { path: "/backups", label: "前往备份管理" };
    default:
      return null;
  }
}

function formatTime(value?: string | null): string {
  if (!value) return "-";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? String(value) : d.toLocaleString("zh-CN");
}

export default function MessageDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [detail, setDetail] = useState<MessageDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [notFound, setNotFound] = useState(false);
  const [deleting, setDeleting] = useState(false);

  // P52/T5：删除本人消息（全库唯一删除入口；删除后回消息中心）
  const handleDelete = async () => {
    if (!id || deleting) return;
    setDeleting(true);
    try {
      await messageService.deleteMessage(id);
      antdMessage.success("消息已删除");
      navigate("/messages");
    } catch {
      antdMessage.error("删除失败，请稍后重试");
      setDeleting(false);
    }
  };

  useEffect(() => {
    if (!id) {
      setNotFound(true);
      setLoading(false);
      return;
    }
    let cancelled = false;
    (async () => {
      setLoading(true);
      try {
        const data = await messageService.getDetail(id);
        if (cancelled) return;
        setDetail(data);
        // 进入详情即已读：标记失败不影响阅读（角标下一轮轮询自愈）
        if (data && !data.is_read) {
          messageService.markAsRead(id).catch(() => {});
        }
      } catch {
        if (!cancelled) setNotFound(true);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [id]);

  if (loading) {
    return (
      <div style={{ padding: 24 }}>
        <Spin size="large" style={{ display: "block", margin: "100px auto" }} />
      </div>
    );
  }

  if (notFound || !detail) {
    return (
      <div style={{ padding: 24 }}>
        <Result
          status="404"
          title="消息不存在或已被删除"
          subTitle="可能链接已过期，回到消息中心看看最新通知。"
          extra={
            <Button type="primary" onClick={() => navigate("/messages")}>
              返回消息中心
            </Button>
          }
        />
      </div>
    );
  }

  const status = STATUS_META[detail.workflow_status] || {
    text: detail.workflow_status,
    color: "default",
  };
  const priority = PRIORITY_META[detail.priority] || {
    text: detail.priority,
    color: "default",
  };
  const sceneLink = buildSceneLink(detail.source_type, detail.source_ref);

  return (
    <div style={{ minHeight: "100vh", padding: 24, background: "#f0f2f5" }}>
      <Space style={{ marginBottom: 16 }}>
        <Button
          icon={<ArrowLeftOutlined />}
          onClick={() => navigate("/messages")}
        >
          返回消息中心
        </Button>
        {sceneLink && (
          <Button
            type="primary"
            icon={<LinkOutlined />}
            onClick={() => navigate(sceneLink.path)}
          >
            {sceneLink.label}
          </Button>
        )}
        <Popconfirm
          title="删除这条消息？"
          description="时间线会一并删除，删后不可恢复。"
          okText="删除"
          cancelText="取消"
          okButtonProps={{ danger: true }}
          onConfirm={handleDelete}
        >
          <Button danger icon={<DeleteOutlined />} loading={deleting}>
            删除
          </Button>
        </Popconfirm>
      </Space>

      <Card>
        <Title level={4} style={{ marginTop: 0 }}>
          {!detail.is_read && <Tag color="blue">未读</Tag>}
          {detail.title}
        </Title>

        <Space wrap style={{ marginBottom: 16 }}>
          <Tag color="purple">
            {BUSINESS_TYPE_LABELS[detail.business_type] || detail.business_type}
          </Tag>
          <Tag color={status.color}>{status.text}</Tag>
          <Tag color={priority.color}>{priority.text}</Tag>
        </Space>

        {detail.summary && (
          <Paragraph type="secondary" style={{ whiteSpace: "pre-wrap" }}>
            {detail.summary}
          </Paragraph>
        )}

        <Descriptions bordered size="small" column={{ xs: 1, sm: 2 }} style={{ marginBottom: 24 }}>
          <Descriptions.Item label="来源类型">
            {detail.source_type || "-"}
          </Descriptions.Item>
          <Descriptions.Item label="现场锚点">
            {detail.source_ref ? (
              <Text copyable={{ text: detail.source_ref }}>
                {detail.source_ref}
              </Text>
            ) : (
              "-"
            )}
          </Descriptions.Item>
          <Descriptions.Item label="创建时间">
            {formatTime(detail.created_at)}
          </Descriptions.Item>
          <Descriptions.Item label="更新时间">
            {formatTime(detail.updated_at)}
          </Descriptions.Item>
        </Descriptions>

        {detail.content && (
          <Paragraph
            style={{
              whiteSpace: "pre-wrap",
              background: "#fafafa",
              padding: 12,
              borderRadius: 6,
            }}
          >
            {detail.content}
          </Paragraph>
        )}

        <Title level={5}>处理时间线</Title>
        {(detail.timeline_events || []).length === 0 ? (
          <Text type="secondary">暂无时间线事件</Text>
        ) : (
          <Timeline
            items={[...(detail.timeline_events || [])].reverse().map((ev, idx) => ({
              key: idx,
              color:
                ev.event_type.includes("approved") ||
                ev.event_type.includes("success")
                  ? "green"
                  : ev.event_type.includes("rejected") ||
                      ev.event_type.includes("failed") ||
                      ev.event_type.includes("timed_out")
                    ? "red"
                    : "blue",
              children: (
                <Space direction="vertical" size={0}>
                  <Text strong>{ev.description || ev.event_type}</Text>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {formatTime(ev.event_time)}
                    {ev.operator ? ` · 操作人：${ev.operator}` : ""}
                  </Text>
                </Space>
              ),
            }))}
          />
        )}
      </Card>
    </div>
  );
}