/**
 * ChannelDepsPanel — 频道依赖检测与一键安装（2026-12-27 扩展安装中心）。
 *
 * 打开频道配置抽屉时自动检测该频道的 Python 依赖是否已安装；
 * 缺包时给出清单和「安装」按钮（POST /deps/install → dep_hub 统一安装器，
 * 落点 shared_runtime 持久卷，容器重建不丢）。
 *
 * 无依赖的频道（console/xiaoyi 等）不渲染任何东西。
 */
import { useCallback, useEffect, useState } from "react";
import { Alert, Button, Space, Typography } from "antd";
import {
  CheckCircleOutlined,
  ReloadOutlined,
} from "@ant-design/icons";
import { useTranslation } from "react-i18next";

import { channelApi } from "../../../../api/modules/channel";
import type { ChannelDepsInfo } from "../../../../api/types";
import { useAppMessage } from "../../../../hooks/useAppMessage";

const { Text } = Typography;

interface ChannelDepsPanelProps {
  channelKey: string | null;
  canWrite?: boolean;
}

export function ChannelDepsPanel({
  channelKey,
  canWrite = true,
}: ChannelDepsPanelProps) {
  const { t } = useTranslation();
  const { message } = useAppMessage();
  const [loading, setLoading] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [info, setInfo] = useState<ChannelDepsInfo | null>(null);
  const [offlineMode, setOfflineMode] = useState(false);
  const [failed, setFailed] = useState(false);

  const fetchStatus = useCallback(
    async (silent = false) => {
      if (!channelKey) {
        setInfo(null);
        return;
      }
      if (!silent) setLoading(true);
      try {
        const data = await channelApi.getDepsStatus();
        setOfflineMode(Boolean(data.offline_mode));
        const entry = data.channels?.[channelKey];
        // 无依赖声明（或自定义频道）→ 不渲染
        setInfo(entry && entry.deps.length > 0 ? entry : null);
        setFailed(false);
      } catch {
        setFailed(true);
        setInfo(null);
      } finally {
        setLoading(false);
      }
    },
    [channelKey],
  );

  useEffect(() => {
    if (channelKey) {
      void fetchStatus();
    }
  }, [channelKey, fetchStatus]);

  const handleInstall = useCallback(async () => {
    if (!channelKey) return;
    setInstalling(true);
    try {
      const result = await channelApi.installChannelDeps(channelKey);
      const items = result.results || [];
      const okCount = items.filter((r) => r.ok).length;
      if (result.ok) {
        message.success(t("channels.depsInstallSuccess"));
      } else if (okCount > 0) {
        message.warning(t("channels.depsInstallPartial"));
      } else {
        const firstErr = items.find((r) => !r.ok);
        message.error(
          `${t("channels.depsInstallFailed")}${
            firstErr ? `: ${firstErr.spec} [${firstErr.status}]` : ""
          }`,
        );
      }
      await fetchStatus(true);
    } catch (e) {
      message.error(
        `${t("channels.depsInstallFailed")}: ${e instanceof Error ? e.message : String(e)}`,
      );
    } finally {
      setInstalling(false);
    }
  }, [channelKey, fetchStatus, message, t]);

  if (!channelKey || loading || failed || !info) {
    return null;
  }

  if (info.all_installed) {
    return (
      <div style={{ marginBottom: 16 }}>
        <Space size={6}>
          <CheckCircleOutlined style={{ color: "#52c41a" }} />
          <Text type="secondary" style={{ fontSize: 12 }}>
            {t("channels.depsReady")}
          </Text>
        </Space>
      </div>
    );
  }

  return (
    <div style={{ marginBottom: 16 }}>
      <Alert
        type="warning"
        showIcon
        message={t("channels.depsMissing", { count: info.missing.length })}
        description={
          <Space direction="vertical" size={4} style={{ width: "100%" }}>
            {info.missing.map((spec) => (
              <Text key={spec} code style={{ fontSize: 12 }}>
                {spec}
              </Text>
            ))}
            {offlineMode && (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {t("channels.depsOfflineHint")}
              </Text>
            )}
            {canWrite && (
              <Button
                size="small"
                type="primary"
                loading={installing}
                onClick={() => void handleInstall()}
                style={{ marginTop: 4 }}
              >
                {installing
                  ? t("channels.depsInstalling")
                  : t("channels.depsInstall")}
              </Button>
            )}
          </Space>
        }
        action={
          <Button
            size="small"
            type="text"
            icon={<ReloadOutlined />}
            onClick={() => void fetchStatus()}
          />
        }
      />
    </div>
  );
}