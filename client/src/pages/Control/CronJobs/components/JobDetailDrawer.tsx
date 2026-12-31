import { useEffect, useState } from "react";
import { Drawer, Table } from "@agentscope-ai/design";
import { Alert, Descriptions, Spin, Tag } from "antd";
import type { ColumnsType } from "antd/es/table";
import dayjs from "dayjs";
import { useTranslation } from "react-i18next";
import { cronJobApi } from "../../../../api/modules/cronjob";
import type {
  CronExecutionRecord,
  CronJobView,
} from "../../../../api/types";

interface JobDetailDrawerProps {
  open: boolean;
  jobId: string | null;
  onClose: () => void;
}

const STATUS_COLORS: Record<string, string> = {
  success: "green",
  error: "red",
  running: "blue",
  skipped: "default",
  cancelled: "default",
};

const fmtTime = (value?: string | null): string =>
  value ? dayjs(value).format("YYYY-MM-DD HH:mm:ss") : "—";

const truncate = (text: string, max = 2000): string =>
  text.length > max ? `${text.slice(0, max)}…` : text;

/**
 * Read-only detail drawer for a cron job (2026-12-31).
 *
 * The backend already exposed GET /cron/jobs/{id} (with runtime state) and
 * GET /cron/jobs/{id}/history, but the console never called them. This
 * drawer surfaces spec + state + last-20 executions in one place.
 */
export function JobDetailDrawer({
  open,
  jobId,
  onClose,
}: JobDetailDrawerProps) {
  const { t } = useTranslation();
  const [loading, setLoading] = useState(false);
  const [view, setView] = useState<CronJobView | null>(null);
  const [history, setHistory] = useState<CronExecutionRecord[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open || !jobId) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    setView(null);
    setHistory([]);
    Promise.all([
      cronJobApi.getCronJob(jobId),
      cronJobApi.getCronJobHistory(jobId, 20),
    ])
      .then(([jobView, records]) => {
        if (cancelled) return;
        setView(jobView);
        setHistory(records ?? []);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        console.error("Failed to load cron job detail:", err);
        setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, jobId]);

  const statusTag = (status?: string | null) =>
    status ? (
      <Tag color={STATUS_COLORS[status] ?? "default"}>
        {t(
          `cronJobs.detailStatus${status.charAt(0).toUpperCase()}${status.slice(1)}`,
        )}
      </Tag>
    ) : (
      <span>—</span>
    );

  const contentText = view
    ? view.task_type === "text"
      ? view.text ?? ""
      : truncate(
          JSON.stringify(view.request?.input ?? view.request ?? "", null, 2),
        )
    : "";

  const historyColumns: ColumnsType<CronExecutionRecord> = [
    {
      title: t("cronJobs.detailRunAt"),
      dataIndex: "run_at",
      key: "run_at",
      width: 170,
      render: (value: string) => fmtTime(value),
    },
    {
      title: t("cronJobs.detailResult"),
      dataIndex: "status",
      key: "status",
      width: 90,
      render: (value: CronExecutionRecord["status"]) => statusTag(value),
    },
    {
      title: t("cronJobs.detailDuration"),
      dataIndex: "duration_seconds",
      key: "duration_seconds",
      width: 100,
      render: (value: number) =>
        typeof value === "number" ? value.toFixed(1) : "—",
    },
    {
      title: t("cronJobs.detailTrigger"),
      dataIndex: "trigger_type",
      key: "trigger_type",
      width: 90,
    },
    {
      title: t("cronJobs.detailError"),
      dataIndex: "error",
      key: "error",
      ellipsis: { showTitle: true },
      render: (value?: string | null) => value || "—",
    },
  ];

  const sectionStyle = { marginTop: 16 };

  return (
    <Drawer
      open={open}
      onClose={onClose}
      title={t("cronJobs.detailTitle")}
      width={560}
    >
      <Spin spinning={loading}>
        {error ? (
          <Alert
            type="error"
            showIcon
            message={t("cronJobs.detailLoadFailed")}
            description={error}
          />
        ) : view ? (
          <>
            <Descriptions
              title={t("cronJobs.detailBasic")}
              column={1}
              size="small"
              bordered
            >
              <Descriptions.Item label={t("cronJobs.name")}>
                {view.name}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.enabled")}>
                {view.enabled ? (
                  <Tag color="green">{t("common.enabled")}</Tag>
                ) : (
                  <Tag>{t("common.disabled")}</Tag>
                )}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.taskType")}>
                {view.task_type === "text"
                  ? t("cronJobs.detailTaskTypeText")
                  : t("cronJobs.detailTaskTypeAgent")}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.detailAgentId")}>
                {view.agent_id || "default"}
              </Descriptions.Item>
            </Descriptions>

            <Descriptions
              title={t("cronJobs.detailSchedule")}
              column={1}
              size="small"
              bordered
              style={sectionStyle}
            >
              <Descriptions.Item label={t("cronJobs.scheduleCron")}>
                {view.schedule?.cron}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.scheduleTimezone")}>
                {view.schedule?.timezone}
              </Descriptions.Item>
            </Descriptions>

            <Descriptions
              title={t("cronJobs.detailContent")}
              column={1}
              size="small"
              bordered
              style={sectionStyle}
            >
              <Descriptions.Item label={t("cronJobs.taskText")}>
                <pre
                  style={{
                    margin: 0,
                    whiteSpace: "pre-wrap",
                    wordBreak: "break-all",
                    maxHeight: 240,
                    overflow: "auto",
                  }}
                >
                  {contentText || "—"}
                </pre>
              </Descriptions.Item>
            </Descriptions>

            <Descriptions
              title={t("cronJobs.detailDispatch")}
              column={1}
              size="small"
              bordered
              style={sectionStyle}
            >
              <Descriptions.Item label={t("cronJobs.dispatchChannel")}>
                {view.dispatch?.channel}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.dispatchMode")}>
                {view.dispatch?.mode}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.dispatchTargetUserId")}>
                {view.dispatch?.target?.user_id}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.dispatchTargetSessionId")}>
                {view.dispatch?.target?.session_id}
              </Descriptions.Item>
            </Descriptions>

            <Descriptions
              title={t("cronJobs.detailRuntime")}
              column={1}
              size="small"
              bordered
              style={sectionStyle}
            >
              <Descriptions.Item label={t("cronJobs.runtimeMaxConcurrency")}>
                {view.runtime?.max_concurrency}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.runtimeTimeoutSeconds")}>
                {view.runtime?.timeout_seconds}
              </Descriptions.Item>
              <Descriptions.Item
                label={t("cronJobs.runtimeMisfireGraceSeconds")}
              >
                {view.runtime?.misfire_grace_seconds}
              </Descriptions.Item>
            </Descriptions>

            <Descriptions
              title={t("cronJobs.detailRuntimeState")}
              column={1}
              size="small"
              bordered
              style={sectionStyle}
            >
              <Descriptions.Item label={t("cronJobs.detailNextRun")}>
                {fmtTime(view.state?.next_run_at)}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.detailLastRun")}>
                {view.state?.last_run_at
                  ? fmtTime(view.state.last_run_at)
                  : t("cronJobs.detailNever")}
              </Descriptions.Item>
              <Descriptions.Item label={t("cronJobs.detailLastStatus")}>
                {statusTag(view.state?.last_status)}
              </Descriptions.Item>
              {view.state?.last_error ? (
                <Descriptions.Item label={t("cronJobs.detailLastError")}>
                  <span
                    title={view.state.last_error}
                    style={{
                      display: "inline-block",
                      maxWidth: 360,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {view.state.last_error}
                  </span>
                </Descriptions.Item>
              ) : null}
            </Descriptions>

            <h4 style={{ margin: "16px 0 8px" }}>
              {t("cronJobs.detailHistory")}
            </h4>
            <Table
              columns={historyColumns}
              dataSource={history}
              rowKey={(_, index) => String(index)}
              size="small"
              loading={loading}
              pagination={false}
              scroll={{ y: 240 }}
              locale={{ emptyText: t("cronJobs.detailNoHistory") }}
            />
          </>
        ) : null}
      </Spin>
    </Drawer>
  );
}