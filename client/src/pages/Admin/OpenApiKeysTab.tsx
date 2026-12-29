import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert, Button, Card, DatePicker, Form, Input, InputNumber, Modal, Popconfirm,
  Select, Space, Switch, Table, Tag, Tooltip, Typography, message,
} from 'antd';
import dayjs from 'dayjs';
import {
  KeyOutlined, PlusOutlined, ReloadOutlined, CopyOutlined,
  RotateLeftOutlined, StopOutlined, CheckCircleOutlined,
} from '@ant-design/icons';
import { getApiToken } from '@/api/config';

const { Paragraph, Text } = Typography;

interface OpenKey {
  id: string;
  name: string;
  scene_id: string;
  owner_user: string;
  key_prefix: string;
  map_users: boolean;
  provider_id: string;
  rate_limit_per_min: number | null;
  token_quota_monthly: number | null;
  ip_whitelist: string;
  origin_whitelist: string;
  enabled: boolean;
  expires_at: number | null;
  created_by: string;
  created_at: number;
  last_used_at: number | null;
}

interface SceneItem {
  id: string;
  name: string;
  description?: string;
  status?: string;
}

function authHeaders(): Record<string, string> {
  return {
    'Content-Type': 'application/json',
    Authorization: `Bearer ${getApiToken()}`,
  };
}

function fmtTs(ts: number | null): string {
  if (!ts) return '—';
  return new Date(ts * 1000).toLocaleString();
}

export default function OpenApiKeysTab() {
  const [keys, setKeys] = useState<OpenKey[]>([]);
  const [scenes, setScenes] = useState<SceneItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [showDisabled, setShowDisabled] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [plainKey, setPlainKey] = useState<string | null>(null);
  const [form] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetch(
        `/api/admin/open-keys?include_disabled=${showDisabled}`,
        { headers: { Authorization: `Bearer ${getApiToken()}` } },
      );
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      setKeys(data.keys || []);
    } catch {
      message.error('加载 API 密钥失败');
    } finally {
      setLoading(false);
    }
  }, [showDisabled]);

  const loadScenes = useCallback(async () => {
    try {
      const res = await fetch('/api/admin/scenes', {
        headers: { Authorization: `Bearer ${getApiToken()}` },
      });
      if (!res.ok) return;
      const data = await res.json();
      setScenes(data.scenes || []);
    } catch {
      /* 场景加载失败不阻塞密钥列表 */
    }
  }, []);

  useEffect(() => {
    load();
    loadScenes();
  }, [load, loadScenes]);

  const handleCreate = async () => {
    const values = await form.validateFields();
    setCreating(true);
    try {
      const res = await fetch('/api/admin/open-keys', {
        method: 'POST',
        headers: authHeaders(),
        body: JSON.stringify(values),
      });
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      setCreateOpen(false);
      form.resetFields();
      setPlainKey(data.api_key);
      load();
    } catch {
      message.error('创建密钥失败');
    } finally {
      setCreating(false);
    }
  };

  const handleToggle = async (row: OpenKey) => {
    try {
      const res = await fetch(`/api/admin/open-keys/${row.id}`, {
        method: 'PATCH',
        headers: authHeaders(),
        body: JSON.stringify({ enabled: !row.enabled }),
      });
      if (!res.ok) throw new Error(String(res.status));
      message.success(row.enabled ? '已禁用' : '已启用');
      load();
    } catch {
      message.error('操作失败');
    }
  };

  const handleRotate = async (row: OpenKey) => {
    try {
      const res = await fetch(`/api/admin/open-keys/${row.id}/rotate`, {
        method: 'POST',
        headers: authHeaders(),
      });
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      setPlainKey(data.api_key);
      load();
    } catch {
      message.error('轮换失败');
    }
  };

  const handleDelete = async (row: OpenKey) => {
    try {
      const res = await fetch(`/api/admin/open-keys/${row.id}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${getApiToken()}` },
      });
      if (!res.ok) throw new Error(String(res.status));
      message.success('已删除');
      load();
    } catch {
      message.error('删除失败');
    }
  };

  const sceneName = useMemo(() => {
    const map = new Map(scenes.map((s) => [s.id, s.name]));
    return (id: string) => map.get(id) || id;
  }, [scenes]);

  const columns = [
    {
      title: '名称',
      dataIndex: 'name',
      key: 'name',
      render: (v: string, r: OpenKey) => (
        <Space>
          <Text strong>{v}</Text>
          {r.map_users && <Tag color="purple">映射用户</Tag>}
          {!r.enabled && <Tag>已禁用</Tag>}
        </Space>
      ),
    },
    {
      title: '场景',
      dataIndex: 'scene_id',
      key: 'scene_id',
      render: (v: string) => sceneName(v),
    },
    {
      title: '密钥前缀',
      dataIndex: 'key_prefix',
      key: 'key_prefix',
      render: (v: string) => <Text code>{v}…</Text>,
    },
    {
      title: '限流/分',
      dataIndex: 'rate_limit_per_min',
      key: 'rate_limit_per_min',
      render: (v: number | null) => v ?? '不限',
    },
    {
      title: '月配额',
      dataIndex: 'token_quota_monthly',
      key: 'token_quota_monthly',
      render: (v: number | null) => v ?? '不限',
    },
    {
      title: '最近使用',
      dataIndex: 'last_used_at',
      key: 'last_used_at',
      render: (v: number | null) => fmtTs(v),
    },
    {
      title: '操作',
      key: 'actions',
      render: (_: unknown, r: OpenKey) => (
        <Space>
          <Button size="small" onClick={() => handleRotate(r)}>
            <RotateLeftOutlined /> 轮换
          </Button>
          <Button
            size="small"
            danger={r.enabled}
            onClick={() => handleToggle(r)}
          >
            {r.enabled ? <StopOutlined /> : <CheckCircleOutlined />}
            {r.enabled ? '禁用' : '启用'}
          </Button>
          <Popconfirm title="确认删除该密钥？" onConfirm={() => handleDelete(r)}>
            <Button size="small" danger>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <Card
      title={<><KeyOutlined /> 对外 API 密钥</>}
      extra={
        <Space>
          <Tooltip title="包含已禁用">
            <Switch
              checked={showDisabled}
              onChange={setShowDisabled}
              checkedChildren="全部"
              unCheckedChildren="启用"
            />
          </Tooltip>
          <Button icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
            创建密钥
          </Button>
        </Space>
      }
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message="明文密钥仅在创建/轮换时显示一次，请立即复制保存；遗失只能轮换。"
      />
      <Table
        rowKey="id"
        loading={loading}
        dataSource={keys}
        columns={columns}
        pagination={{ pageSize: 20 }}
      />

      <Modal
        title="创建对外 API 密钥"
        open={createOpen}
        onOk={handleCreate}
        confirmLoading={creating}
        onCancel={() => setCreateOpen(false)}
        okText="创建"
        destroyOnClose
      >
        <Form form={form} layout="vertical">
          <Form.Item
            name="name"
            label="名称"
            rules={[{ required: true, message: '请输入密钥名称' }]}
          >
            <Input placeholder="例如：OA 智能客服" />
          </Form.Item>
          <Form.Item
            name="scene_id"
            label="锁定场景"
            rules={[{ required: true, message: '请选择场景' }]}
            extra="密钥只能调用该场景；请求方无法切换"
          >
            <Select
              showSearch
              placeholder="选择场景"
              options={scenes.map((s) => ({ value: s.id, label: s.name }))}
            />
          </Form.Item>
          <Form.Item name="owner_user" label="属主用户" extra="留空则需手动填写（模式 A 必填）">
            <Input placeholder="例如：svc_oa" />
          </Form.Item>
          <Form.Item
            name="map_users"
            label="按 user 字段映射终端用户"
            valuePropName="checked"
            extra="开启后每次调用须传 user 字段；关闭则所有调用共享属主身份"
          >
            <Switch />
          </Form.Item>
          <Space size="large">
            <Form.Item name="rate_limit_per_min" label="限流（次/分钟）">
              <InputNumber min={1} placeholder="不限" />
            </Form.Item>
            <Form.Item name="token_quota_monthly" label="月 Token 配额">
              <InputNumber min={1} placeholder="不限" />
            </Form.Item>
          </Space>
          <Form.Item
            name="expires_at"
            label="过期时间"
            extra="留空则永不过期"
            getValueProps={(v: number | null | undefined) => ({
              value: v ? dayjs(v * 1000) : null,
            })}
            normalize={(v: dayjs.Dayjs | null) => (v ? v.unix() : null)}
          >
            <DatePicker
              showTime
              allowClear
              style={{ width: '100%' }}
              placeholder="选择过期时间（永不过期可留空）"
            />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="密钥已生成"
        open={!!plainKey}
        onOk={() => setPlainKey(null)}
        onCancel={() => setPlainKey(null)}
        okText="我已复制保存"
        cancelButtonProps={{ style: { display: 'none' } }}
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="此密钥仅此一次可见，关闭后将无法再次查看"
        />
        <Paragraph copyable={{ text: plainKey || '', icon: <CopyOutlined /> }}>
          <Text code style={{ fontSize: 13, wordBreak: 'break-all' }}>
            {plainKey}
          </Text>
        </Paragraph>
      </Modal>
    </Card>
  );
}