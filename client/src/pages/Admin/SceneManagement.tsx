// Admin scene management page
import React, { useState, useEffect, useMemo } from 'react';
import {
  Table,
  Button,
  Space,
  Modal,
  Form,
  Input,
  Select,
  Tag,
  message,
  Popconfirm,
  InputNumber,
  Tooltip,
} from 'antd';
import {
  PlusOutlined,
  EditOutlined,
  DeleteOutlined,
  SwapOutlined,
  DownloadOutlined,
  UploadOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import type { SceneConfig } from '../Workbench/types';
import styles from './SceneManagement.module.less';
import { getApiToken } from '../../api/config';
import { PrimaryTagSelector, OtherTagsSelector } from './TagSelectors';
import { skillApi } from '../../api/modules/skill';

const { Option } = Select;
const { TextArea } = Input;

// Tag interface
interface TagConfig {
  id: string;
  name: string;
  icon: string;
  type: 'dimension' | 'category' | 'industry' | 'frequency';
  parent_id?: string;
  enabled: boolean;
}

const SceneManagement: React.FC = () => {
  const [scenes, setScenes] = useState<SceneConfig[]>([]);
  const [tags, setTags] = useState<TagConfig[]>([]);
  const [loading, setLoading] = useState(true);
  const [modalVisible, setModalVisible] = useState(false);
  const [editingScene, setEditingScene] = useState<SceneConfig | null>(null);
  const [filterTag, setFilterTag] = useState<string>('all');
  // 状态筛选：管理端列表**默认含停用与已删除**（管理员要能看见并恢复），
  // 所以必须给一个显式筛子，否则「列表里怎么有已删除的」会一直被当成 bug。
  const [filterStatus, setFilterStatus] = useState<string>('all');
  const [form] = Form.useForm();
  const [skillOptions, setSkillOptions] = useState<{ label: string; value: string }[]>([]);

  // Build tag id -> name map
  const tagNameMap = useMemo(() => {
    const map: Record<string, string> = {};
    tags.forEach(tag => {
      map[tag.id] = `${tag.icon} ${tag.name}`;
    });
    return map;
  }, [tags]);

  // Filter scenes by tag and status
  const filteredScenes = useMemo(() => {
    return scenes.filter(scene => {
      if (filterStatus !== 'all' && (scene.status || 'active') !== filterStatus) {
        return false;
      }
      if (filterTag === 'all') {
        return true;
      }
      // Check primary_tag_id
      if (scene.primary_tag_id === filterTag) {
        return true;
      }
      // Check tag_ids
      if (scene.tag_ids && scene.tag_ids.includes(filterTag)) {
        return true;
      }
      return false;
    });
  }, [scenes, filterTag, filterStatus]);

  // 状态计数（用于筛子上的数字，让「有多少已删除」一眼可见）
  const statusCounts = useMemo(() => {
    const counts: Record<string, number> = { active: 0, disabled: 0, deleted: 0 };
    scenes.forEach(scene => {
      const key = scene.status || 'active';
      counts[key] = (counts[key] || 0) + 1;
    });
    return counts;
  }, [scenes]);

  // Get category tags for filter dropdown
  const categoryTags = useMemo(() => {
    return tags.filter(tag => tag.type === 'category' && tag.enabled);
  }, [tags]);

  useEffect(() => {
    loadData();
  }, []);

  const loadData = async () => {
    await Promise.all([loadScenes(), loadTags(), loadSkills()]);
  };

  const loadScenes = async () => {
    try {
      setLoading(true);
      const token = getApiToken();
      const response = await fetch('/api/admin/scenes', {
        headers: {
          'Authorization': `Bearer ${token}`,
        },
      });
      if (!response.ok) {
        throw new Error('Failed to load scenes');
      }
      const data = await response.json();
      setScenes(data.scenes);
    } catch (error) {
      console.error('Failed to load scenes:', error);
      message.error('加载场景失败');
    } finally {
      setLoading(false);
    }
  };

  const loadTags = async () => {
    try {
      const token = getApiToken();
      const response = await fetch('/api/admin/tags?enabled=true', {
        headers: {
          'Authorization': `Bearer ${token}`,
        },
      });
      if (!response.ok) {
        throw new Error('Failed to load tags');
      }
      const data = await response.json();
      setTags(data.tags);
    } catch (error) {
      console.error('Failed to load tags:', error);
    }
  };

  const loadSkills = async () => {
    try {
      const skills = await skillApi.listSkillPoolSkills();
      const options = skills.map((skill: { name: string; description?: string }) => ({
        label: skill.name + (skill.description ? ` — ${skill.description.slice(0, 60)}` : ''),
        value: skill.name,
      }));
      setSkillOptions(options);
    } catch (error) {
      console.error('Failed to load skills:', error);
      // Non-blocking: skill selector still allows manual input in tags mode
    }
  };

  const handleCreate = () => {
    setEditingScene(null);
    form.resetFields();
    void loadSkills();
    setModalVisible(true);
  };

  const handleEdit = (scene: SceneConfig) => {
    setEditingScene(scene);
    form.setFieldsValue({
      name: scene.name,
      icon: scene.icon,
      description: scene.description,
      short_description: scene.short_description,
      primary_tag_id: scene.primary_tag_id,
      tag_ids: scene.tag_ids,
      skills: scene.skills,
      knowledge_bases: scene.knowledge_bases ?? [],
      tools: scene.tools ?? [],
      mcp_servers: scene.mcp_servers ?? [],
      system_prompt: scene.system_prompt,
      welcome_message: scene.welcome_message,
      status: scene.status,
      sort_order: scene.sort_order ?? 0,
    });
    void loadSkills();
    setModalVisible(true);
  };

  // ── 场景 ID 改名（批2：级联引用，dry_run 预览计数）──
  const [renameTarget, setRenameTarget] = useState<SceneConfig | null>(null);
  const [renameNewId, setRenameNewId] = useState('');
  const [renamePreview, setRenamePreview] = useState<Record<string, number> | null>(null);
  const [renameBusy, setRenameBusy] = useState(false);

  const fetchRenamePreview = async (oldId: string, newId: string) => {
    if (!newId || newId === oldId) {
      setRenamePreview(null);
      return;
    }
    try {
      const token = getApiToken();
      const res = await fetch(`/api/admin/scenes/${oldId}/rename`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`,
        },
        body: JSON.stringify({ new_id: newId, dry_run: true }),
      });
      if (!res.ok) {
        setRenamePreview(null);
        return;
      }
      setRenamePreview(await res.json());
    } catch {
      setRenamePreview(null);
    }
  };

  const handleRename = async () => {
    if (!renameTarget || !renameNewId) return;
    setRenameBusy(true);
    try {
      const token = getApiToken();
      const res = await fetch(`/api/admin/scenes/${renameTarget.id}/rename`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`,
        },
        body: JSON.stringify({ new_id: renameNewId, dry_run: false }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        message.error(data.detail || '场景 ID 改名失败');
        return;
      }
      message.success('场景 ID 已改名，引用同步更新');
      setRenameTarget(null);
      setRenameNewId('');
      setRenamePreview(null);
      loadScenes();
    } finally {
      setRenameBusy(false);
    }
  };

  const handleDelete = async (sceneId: string, hardDelete: boolean = false) => {
    try {
      const token = getApiToken();
      const response = await fetch(
        `/api/admin/scenes/${sceneId}?hard_delete=${hardDelete}`,
        {
          method: 'DELETE',
          headers: {
            'Authorization': `Bearer ${token}`,
          },
        }
      );

      if (!response.ok) {
        throw new Error('Failed to delete scene');
      }

      message.success(hardDelete ? '场景已永久删除' : '场景已删除');
      loadScenes();
    } catch (error) {
      console.error('Failed to delete scene:', error);
      message.error('删除场景失败');
    }
  };

  const handleSubmit = async (values: any) => {
    try {
      const token = getApiToken();
      const url = editingScene
        ? `/api/admin/scenes/${editingScene.id}`
        : '/api/admin/scenes';
      const method = editingScene ? 'PATCH' : 'POST';

      // Clean up empty values
      const cleanedValues = { ...values } as Record<string, any>;
      // 模型绑定在后端是一个对象（provider + name），表单里用两个平铺字段录入，
      // 这里收敛成后端要的 model；两个平铺字段不入库。
      const provider = String(cleanedValues.model_provider || '').trim();
      const name = String(cleanedValues.model_name || '').trim();
      delete cleanedValues.model_provider;
      delete cleanedValues.model_name;
      cleanedValues.model = provider || name
        ? { provider, model_name: name }
        : null;
      for (const key of ['knowledge_bases', 'tools', 'mcp_servers']) {
        const list = cleanedValues[key] as string[] | undefined;
        cleanedValues[key] = (list || []).map((v) => String(v).trim()).filter(Boolean);
      }
      const skillCount = Array.isArray(cleanedValues.skills)
        ? cleanedValues.skills.length
        : 0;
      if (skillCount === 0) {
        delete cleanedValues.skills;
      }
      if (!cleanedValues.primary_tag_id) {
        delete cleanedValues.primary_tag_id;
      }
      if (!cleanedValues.tag_ids || cleanedValues.tag_ids.length === 0) {
        delete cleanedValues.tag_ids;
      }

      const response = await fetch(url, {
        method,
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${token}`,
        },
        body: JSON.stringify(cleanedValues),
      });

      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        const errorMsg = errorData.detail || errorData.message || '保存失败';
        throw new Error(errorMsg);
      }

      message.success(editingScene ? '场景已更新' : '场景已创建');
      setModalVisible(false);
      loadScenes();
    } catch (error: any) {
      console.error('Failed to save scene:', error);
      message.error(error.message || '保存场景失败');
    }
  };

  const handleExport = () => {
    try {
      // Export filtered scenes to JSON file
      const exportData = {
        version: '1.0',
        exportTime: new Date().toISOString(),
        total: filteredScenes.length,
        scenes: filteredScenes,
      };

      const blob = new Blob([JSON.stringify(exportData, null, 2)], {
        type: 'application/json',
      });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `scenes-${new Date().toISOString().split('T')[0]}.json`;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(url);

      message.success(`已导出 ${filteredScenes.length} 个场景`);
    } catch (error) {
      console.error('Export failed:', error);
      message.error('导出失败');
    }
  };

  const handleImport = () => {
    // Create file input
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.json';
    
    input.onchange = async (e: any) => {
      const file = e.target.files[0];
      if (!file) return;

      try {
        const text = await file.text();
        const data = JSON.parse(text);

        // Validate import data
        if (!data.scenes || !Array.isArray(data.scenes)) {
          throw new Error('无效的场景数据格式');
        }

        // Import scenes via API
        const token = getApiToken();
        let successCount = 0;
        let failCount = 0;

        for (const scene of data.scenes) {
          try {
            const response = await fetch('/api/admin/scenes', {
              method: 'POST',
              headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}`,
              },
              body: JSON.stringify(scene),
            });

            if (response.ok) {
              successCount++;
            } else {
              failCount++;
            }
          } catch (err) {
            failCount++;
          }
        }

        if (successCount > 0) {
          message.success(`成功导入 ${successCount} 个场景${failCount > 0 ? `，失败 ${failCount} 个` : ''}`);
          loadScenes();
        } else {
          message.error('导入失败，所有场景可能已存在');
        }
      } catch (error: any) {
        console.error('Import failed:', error);
        message.error(error.message || '导入失败');
      }
    };

    input.click();
  };

  const columns: ColumnsType<SceneConfig> = [
    {
      title: '场景ID',
      dataIndex: 'id',
      key: 'id',
      width: 150,
      render: (id: string) => <code style={{ fontSize: 12 }}>{id}</code>,
    },
    {
      title: '名称',
      dataIndex: 'name',
      key: 'name',
      width: 120,
      render: (name: string) => <span style={{ fontWeight: 500 }}>{name}</span>,
    },
    {
      title: '图标',
      dataIndex: 'icon',
      key: 'icon',
      width: 60,
      align: 'center',
      render: (icon: string) => <span style={{ fontSize: 20 }}>{icon}</span>,
    },
    {
      title: '标签',
      dataIndex: 'primary_tag_id',
      key: 'tags',
      width: 150,
      render: (primary_tag_id: string, record) => {
        const tags: string[] = [];
        // Add primary tag
        if (primary_tag_id && tagNameMap[primary_tag_id]) {
          tags.push(tagNameMap[primary_tag_id]);
        } else if (record.category) {
          tags.push(record.category);
        }
        // Add other tags
        if (record.tag_ids && record.tag_ids.length > 0) {
          record.tag_ids.forEach(tagId => {
            if (tagNameMap[tagId] && !tags.includes(tagNameMap[tagId])) {
              tags.push(tagNameMap[tagId]);
            }
          });
        }
        
        if (tags.length === 0) return '-';
        
        return (
          <Space size={[2, 2]} wrap>
            {tags.slice(0, 2).map((tag, idx) => (
              <Tag key={idx} style={{ margin: 0, fontSize: 11 }}>{tag}</Tag>
            ))}
            {tags.length > 2 && <span style={{ fontSize: 11, color: '#999' }}>+{tags.length - 2}</span>}
          </Space>
        );
      },
    },
    {
      title: '场景描述',
      dataIndex: 'short_description',
      key: 'description',
      width: 200,
      ellipsis: true,
      render: (desc: string, record) => {
        const text = desc || record.description || '-';
        return <span style={{ color: '#666', fontSize: 12 }}>{text}</span>;
      },
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 80,
      align: 'center',
      render: (status: string) => {
        const colorMap: Record<string, string> = {
          active: 'green',
          disabled: 'orange',
          deleted: 'red',
        };
        const textMap: Record<string, string> = {
          active: '启用',
          disabled: '禁用',
          deleted: '已删除',
        };
        return <Tag color={colorMap[status]} style={{ margin: 0 }}>{textMap[status] || status}</Tag>;
      },
    },
    {
      title: '使用次数',
      dataIndex: 'usage_count',
      key: 'usage_count',
      width: 80,
      align: 'center',
      sorter: (a, b) => (a.usage_count || 0) - (b.usage_count || 0),
      render: (count: number) => <span style={{ fontWeight: 500 }}>{count || 0}</span>,
    },
    {
      title: '操作',
      key: 'actions',
      width: 100,
      fixed: 'right',
      align: 'center',
      render: (_, record) => (
        <Space size="small">
          <Tooltip title="编辑">
            <Button
              type="text"
              size="small"
              icon={<EditOutlined />}
              onClick={() => handleEdit(record)}
            />
          </Tooltip>
          <Tooltip title="改名">
            <Button
              type="text"
              size="small"
              icon={<SwapOutlined />}
              onClick={() => {
                setRenameTarget(record);
                setRenameNewId('');
                setRenamePreview(null);
              }}
            />
          </Tooltip>
          <Popconfirm
            title="确定要删除此场景吗？"
            onConfirm={() => handleDelete(record.id)}
            okText="确定"
            cancelText="取消"
          >
            <Tooltip title="删除">
              <Button type="text" size="small" danger icon={<DeleteOutlined />} />
            </Tooltip>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <div className={styles.sceneManagement}>
      {/* Header with filter and create button */}
      <div style={{ 
        display: 'flex', 
        justifyContent: 'space-between', 
        alignItems: 'center', 
        marginBottom: 16 
      }}>
        <Space>
          <span style={{ fontWeight: 500 }}>按标签筛选：</span>
          <Select
            value={filterTag}
            onChange={setFilterTag}
            style={{ width: 200 }}
            options={[
              { label: '全部标签', value: 'all' },
              ...categoryTags.map(tag => ({
                label: `${tag.icon} ${tag.name}`,
                value: tag.id,
              })),
            ]}
          />
          <span style={{ fontWeight: 500, marginLeft: 12 }}>状态：</span>
          <Select
            value={filterStatus}
            onChange={setFilterStatus}
            style={{ width: 170 }}
            options={[
              { label: '全部状态', value: 'all' },
              { label: `启用 (${statusCounts.active})`, value: 'active' },
              { label: `停用 (${statusCounts.disabled})`, value: 'disabled' },
              { label: `已删除 (${statusCounts.deleted})`, value: 'deleted' },
            ]}
          />
          {(filterTag !== 'all' || filterStatus !== 'all') && (
            <Button onClick={() => { setFilterTag('all'); setFilterStatus('all'); }}>重置</Button>
          )}
          <span style={{ color: '#999', fontSize: 12, marginLeft: 16 }}>
            共 {filteredScenes.length} 个场景（全库 {scenes.length}：启用 {statusCounts.active} /
            停用 {statusCounts.disabled} / 已删除 {statusCounts.deleted}）
          </span>
        </Space>
        
        <Space>
          <Button
            icon={<UploadOutlined />}
            onClick={handleImport}
          >
            导入
          </Button>
          <Button
            icon={<DownloadOutlined />}
            onClick={handleExport}
          >
            导出
          </Button>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={handleCreate}
          >
            新建场景
          </Button>
        </Space>
      </div>

      <Table
        columns={columns}
        dataSource={filteredScenes}
        rowKey="id"
        loading={loading}
        size="small"
        pagination={{
          pageSize: 20,
          showSizeChanger: true,
          showTotal: (total) => `共 ${total} 个场景`,
        }}
        scroll={{ x: 1000 }}
      />

      <Modal
        title={editingScene ? '编辑场景' : '新建场景'}
        open={modalVisible}
        onCancel={() => setModalVisible(false)}
        onOk={() => form.submit()}
        width={600}
        destroyOnClose
      >
        <Form
          form={form}
          layout="vertical"
          onFinish={handleSubmit}
        >
          {!editingScene && (
            <Form.Item
              name="id"
              label="场景ID"
              rules={[
                { required: true, message: '请输入场景ID' },
                { pattern: /^[a-z0-9-]+$/, message: '只能包含小写字母、数字和连字符' },
              ]}
            >
              <Input placeholder="meeting-minutes" />
            </Form.Item>
          )}

          <Form.Item
            name="name"
            label="场景名称"
            rules={[{ required: true, message: '请输入场景名称' }]}
          >
            <Input placeholder="会议纪要助手" />
          </Form.Item>

          <Form.Item
            name="icon"
            label="场景图标"
          >
            <Input placeholder="📝" style={{ width: 100 }} />
          </Form.Item>

          <Form.Item
            name="description"
            label="场景描述"
          >
            <TextArea rows={2} placeholder="专业会议纪要生成助手..." />
          </Form.Item>

          <Form.Item
            name="short_description"
            label="简短描述"
            extra="用于场景卡片显示，建议50字以内"
          >
            <Input placeholder="支持音频转写" />
          </Form.Item>

          <Form.Item
            name="primary_tag_id"
            label="主标签"
            extra="决定场景归属哪个菜单分区"
          >
            <PrimaryTagSelector placeholder="选择主标签" />
          </Form.Item>

          <Form.Item
            name="tag_ids"
            label="其他标签"
            extra="场景属性标签（行业、频率等）"
          >
            <OtherTagsSelector placeholder="选择其他标签" />
          </Form.Item>

          <Form.Item
            name="skills"
            label="关联技能"
            extra="可选择已有技能或输入新技能ID后回车"
          >
            <Select
              mode="tags"
              placeholder="选择已有技能或输入技能ID后回车"
              options={skillOptions}
              optionFilterProp="label"
              showSearch
            />
          </Form.Item>

          <Form.Item
            name="knowledge_bases"
            label="指定知识库"
            extra="场景内优先检索这些知识库；智能体仍可用其它资源"
          >
              <Select
                mode="tags"
                placeholder="输入知识库名称后回车，如：财务制度库"
              />
          </Form.Item>

          <Form.Item
            name="tools"
            label="指定工具"
            extra="完成任务时优先使用这些工具"
          >
              <Select
                mode="tags"
                placeholder="输入工具名后回车，如：execute_shell_command"
              />
          </Form.Item>

          <Form.Item
            name="mcp_servers"
            label="指定 MCP 服务"
            extra="这些 MCP 的工具优先于同类本地工具"
          >
              <Select
                mode="tags"
                placeholder="输入 MCP 服务名后回车，如：oa"
              />
          </Form.Item>

          <Form.Item
            name="system_prompt"
            label="系统提示词"
          >
            <TextArea rows={4} placeholder="你是一个专业的会议纪要助手..." />
          </Form.Item>

          <Form.Item
            name="welcome_message"
            label="欢迎消息"
          >
            <TextArea rows={2} placeholder="您好！我是会议纪要助手..." />
          </Form.Item>

          <Form.Item
            name="sort_order"
            label="排序值"
            extra="数字越小越靠前；相同按创建时间先后"
          >
            <InputNumber min={0} step={1} style={{ width: 120 }} placeholder="0" />
          </Form.Item>

          {editingScene && (
            <Form.Item
              name="status"
              label="状态"
            >
              <Select>
                <Option value="active">启用</Option>
                <Option value="disabled">禁用</Option>
              </Select>
            </Form.Item>
          )}
        </Form>
      </Modal>

      <Modal
        title={`场景 ID 改名：${renameTarget?.name || ''}`}
        open={!!renameTarget}
        onOk={handleRename}
        confirmLoading={renameBusy}
        onCancel={() => {
          setRenameTarget(null);
          setRenamePreview(null);
        }}
        okText="确认改名"
        cancelText="取消"
      >
        <p style={{ color: '#999', fontSize: 12 }}>
          仅小写字母、数字、连字符，首字符须为字母数字；钥匙、用户场景配置、资源引用、智能体目录将同步更新。
        </p>
        <Input
          value={renameNewId}
          onChange={(e) => setRenameNewId(e.target.value.trim())}
          onBlur={() => renameTarget && fetchRenamePreview(renameTarget.id, renameNewId)}
          placeholder="新场景 ID"
        />
        {renamePreview && (
          <div style={{ marginTop: 12, fontSize: 12, color: '#666' }}>
            将同步更新：钥匙 {renamePreview.coapis_api_keys ?? 0} · 资源引用{' '}
            {renamePreview.resource_refs ?? 0} · 用户场景配置 {renamePreview.user_scene_settings ?? 0} ·
            智能体目录 {renamePreview.agent_dir ?? 0}
          </div>
        )}
      </Modal>
    </div>
  );
};

export default SceneManagement;
