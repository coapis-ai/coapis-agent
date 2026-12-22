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
  }
};