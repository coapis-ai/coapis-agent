// Message types for enterprise message system

export interface MessageStats {
  total_received: number;
  unread_count: number;
  today_new: number;
  processing_pending: number;
}

export interface MessageCategoryStat {
  category: string;
  count: number;
}

export interface MessageListItem {
  id: string; // UUID
  title: string;
  summary: string;
  business_type: 'approval_request' | 'callback_notification' | 'external_system_status' | 'ai_agent_task' | 'system_notification';
  workflow_status: 'pending_approval' | 'processing' | 'callback_pending' | 'callback_success' | 'completed' | 'rejected' | 'failed';
  source_type: string;
  /** 「前往现场」锚点：语义由 source_type 决定（approval/channel_send=会话ID，cron/backup=对象ID） */
  source_ref?: string | null;
  priority: 'high' | 'medium' | 'low';
  is_read: boolean;
  created_at: string; // ISO datetime string
  updated_at?: string;
}

export interface MessageListQuery {
  business_type?: string;
  workflow_status?: string;
  is_read?: boolean;
  page: number;
  size: number;
}

export interface MessageListResponse {
  items: MessageListItem[];
  total: number;
  page: number;
  size: number;
}

/** 时间线事件（消息中心独立模块：一次业务事项 = 一条消息 + 一条时间线） */
export interface MessageTimelineEvent {
  event_time: string; // ISO datetime string
  event_type: string;
  description?: string | null;
  operator?: string | null;
}

/** 消息详情（GET /ent/messages/{id}，与后端 MessageDetailResponse 对齐） */
export interface MessageDetail extends MessageListItem {
  content?: string | null;
  callback_info?: Record<string, unknown> | null;
  approval_info?: Record<string, unknown> | null;
  timeline_events: MessageTimelineEvent[];
}