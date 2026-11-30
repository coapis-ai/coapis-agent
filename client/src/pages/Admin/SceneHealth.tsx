/**
 * 场景健康度看板 SceneHealth
 * ---------------------------------------------------------------
 * 回答一个小问题：管理员配的场景，智能体真能用吗？
 *
 * 数据来源：GET /api/admin/scenes/readiness-board
 * 尺子：六段式剧本（角色与目标/何时使用/工作流程/工具与技能/输出规范/边界与兜底）
 *       + 声明的技能必须在运行时真存在 + 剧本正文必须点名声明的技能。
 * 这里只读不写，不改任何场景。
 */
import React, { useCallback, useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Progress,
  Row,
  Space,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import { request } from "@/api";

interface BoardRow {
  scene_id: string;
  name: string;
  category?: string;
  prompt_chars?: number;
  prompt_sections?: number;
  total_sections?: number;
  missing_sections?: string[];
  skills_declared?: string[];
  skills_missing?: string[];
  skills_checked?: boolean;
  issues?: number;
  ready?: boolean;
  score?: number;
  top_issue?: string;
}

interface BoardPayload {
  total?: number;
  ready?: number;
  not_ready?: number;
  ready_ratio?: number;
  installed_skills?: number;
  scenes?: BoardRow[];
}

interface Props {
  userId?: string;
}

const SceneHealth: React.FC<Props> = ({ userId }) => {
  const { t } = useTranslation();
  const [data, setData] = useState<BoardPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string>("");
  const [open, setOpen] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const suffix = userId ? `?user_id=${encodeURIComponent(userId)}` : "";
      const resp = await request.get<BoardPayload>(
        `/admin/scenes/readiness-board${suffix}`,
      );
      setData(resp);
    } catch (e) {
      setError((e as Error)?.message || String(e));
    } finally {
      setLoading(false);
    }
  }, [userId]);

  useEffect(() => {
    if (!open) return;
    if (data || loading) return;
    void load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const rows = data?.scenes ?? [];
  const broken = rows.filter((r) => !r.ready);
  const ratio = Math.round((data?.ready_ratio ?? 0) * 100);

  const columns = [
    {
      title: t("sceneHealth.colName", "场景"),
      dataIndex: "name",
      key: "name",
      width: 190,
      render: (v: string, r: BoardRow) => (
        <Space size={4}>
          <span>{v}</span>
          {r.category ? <Tag>{r.category}</Tag> : null}
        </Space>
      ),
    },
    {
      title: t("sceneHealth.colScore", "达标度"),
      dataIndex: "score",
      key: "score",
      width: 90,
      render: (v?: number) => (
        <Tag color={(v ?? 0) >= 100 ? "green" : (v ?? 0) >= 60 ? "orange" : "red"}>
          {v ?? 0}
        </Tag>
      ),
    },
    {
      title: t("sceneHealth.colSections", "六段式"),
      key: "sections",
      width: 110,
      render: (_: unknown, r: BoardRow) => (
        <span>
          {r.prompt_sections ?? 0}/{r.total_sections ?? 6}
        </span>
      ),
    },
    {
      title: t("sceneHealth.colSkills", "技能"),
      key: "skills",
      width: 220,
      render: (_: unknown, r: BoardRow) => {
        const declared = r.skills_declared ?? [];
        if (!declared.length) {
          return <Tag>{t("sceneHealth.noSkill", "未声明技能")}</Tag>;
        }
        const missing = new Set(r.skills_missing ?? []);
        return (
          <Space size={2} wrap>
            {declared.map((s) => (
              <Tag key={s} color={missing.has(s) ? "red" : "green"}>
                {s}
              </Tag>
            ))}
          </Space>
        );
      },
    },
    {
      title: t("sceneHealth.colIssue", "最要紧的一条"),
      dataIndex: "top_issue",
      key: "top_issue",
      render: (v: string, r: BoardRow) => {
        const all = r.missing_sections ?? [];
        return (
          <Tooltip
            title={
              all.length ? (
                <div>
                  {all.map((p, i) => (
                    <div key={i}>· {p}</div>
                  ))}
                </div>
              ) : (
                ""
              )
            }
          >
            <Typography.Text style={{ fontSize: 12 }}>{v || "-"}</Typography.Text>
          </Tooltip>
        );
      },
    },
  ];

  return (
    <Card
      size="small"
      style={{ marginBottom: 16 }}
      title={
        <Space>
          <span>{t("sceneHealth.title", "场景健康度")}</span>
          <Tooltip
            title={t(
              "sceneHealth.hint",
              "尺子：六段式剧本齐备 + 声明的技能在运行时真实存在 + 正文点名技能。只读，不改动场景。",
            )}
          >
            <Tag>{t("sceneHealth.readonly", "只读体检")}</Tag>
          </Tooltip>
        </Space>
      }
      extra={
        <Space>
          <Button
            size="small"
            type="text"
            onClick={() => setOpen((v) => !v)}
          >
            {open
              ? t("sceneHealth.collapse", "收起")
              : t("sceneHealth.expand", "展开体检")}
          </Button>
          {open ? (
            <Button
              size="small"
              icon={<ReloadOutlined />}
              loading={loading}
              onClick={() => void load()}
            />
          ) : null}
        </Space>
      }
    >
      {!open ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t(
            "sceneHealth.collapsedTip",
            "点开可以看出：哪些场景剧本太薄、哪些技能声明了但运行时不存在。",
          )}
        </Typography.Text>
      ) : null}

      {open ? (
        <>
          {error ? (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message={t("sceneHealth.loadFail", "体检数据取不到")}
              description={error}
            />
          ) : null}

          <Row gutter={16} style={{ marginBottom: 12 }}>
            <Col span={6}>
              <Statistic
                title={t("sceneHealth.statTotal", "在跑场景")}
                value={data?.total ?? 0}
                loading={loading}
              />
            </Col>
            <Col span={6}>
              <Statistic
                title={t("sceneHealth.statReady", "剧本合格")}
                value={data?.ready ?? 0}
                valueStyle={{ color: "#3f8600" }}
                loading={loading}
              />
            </Col>
            <Col span={6}>
              <Statistic
                title={t("sceneHealth.statBroken", "待补全")}
                value={data?.not_ready ?? 0}
                valueStyle={{ color: data?.not_ready ? "#cf1322" : "#3f8600" }}
                loading={loading}
              />
            </Col>
            <Col span={6}>
              <Statistic
                title={t("sceneHealth.statSkills", "运行时可用技能")}
                value={data?.installed_skills ?? 0}
                loading={loading}
              />
            </Col>
          </Row>

          <div style={{ marginBottom: 12 }}>
            <Space style={{ width: "100%" }}>
              <span style={{ fontSize: 12 }}>
                {t("sceneHealth.ratio", "剧本合格率")}
              </span>
              <Progress
                percent={ratio}
                size="small"
                style={{ width: 260 }}
                status={ratio >= 80 ? "success" : "active"}
              />
            </Space>
          </div>

          <Table
            size="small"
            rowKey="scene_id"
            loading={loading}
            dataSource={broken}
            columns={columns}
            pagination={{ pageSize: 8, size: "small" }}
            locale={{
              emptyText: t(
                "sceneHealth.allGood",
                "全部场景剧本合格，没有待补全项。",
              ),
            }}
          />
        </>
      ) : null}
    </Card>
  );
};

export default SceneHealth;
