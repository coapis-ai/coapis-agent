// Message service for enterprise message system

import { request } from '../request';
import type { MessageStats, MessageCategoryStat, MessageListQuery, MessageListResponse, MessageDetail } from '../types/message';

export const messageService = {
  getStats: async (): Promise<MessageStats> => {
    return request.get('/ent/messages/stats');
  },

  getCategoryStats: async (): Promise<MessageCategoryStat[]> => {
    return request.get('/ent/messages/categories/stats');
  },

  getList: async (query: MessageListQuery): Promise<MessageListResponse> => {
    return request.post('/ent/messages/list', query);
  },

  getDetail: async (id: string): Promise<MessageDetail> => {
    return request.get(`/ent/messages/${encodeURIComponent(id)}`);
  },

  markAsRead: async (messageId: string): Promise<{ success: boolean; marked: number }> => {
    return request.post('/ent/messages/mark-as-read', { message_id: messageId });
  },

  // P52/T5：全部已读（仅自己名下的消息）
  markAllAsRead: async (): Promise<{ success: boolean; marked: number }> => {
    return request.post('/ent/messages/mark-all-read');
  },

  // P52/T5：删除本人消息（非本人 404；时间线由后端级联清理）
  deleteMessage: async (messageId: string): Promise<{ success: boolean; deleted: boolean }> => {
    return request.delete(`/ent/messages/${encodeURIComponent(messageId)}`);
  }
};