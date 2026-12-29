import React, { useState } from "react";
import { Modal } from "@agentscope-ai/design";
import { AppstoreOutlined, CloseOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import type { ProviderInfo, ActiveModelsInfo } from "../../../../../api/types";
import { ProviderConfigModal, ModelManageModal } from "../modals";
import api from "../../../../../api";
import { useAppMessage } from "../../../../../hooks/useAppMessage";
import styles from "../../index.module.less";
import { ProviderIcon } from "../ProviderIconComponent";

interface UnreadyProviderTilesProps {
  providers: ProviderInfo[];
  activeModels: ActiveModelsInfo | null;
  onSaved: () => void;
}

/** 提供商是否已配好凭据（与页面/卡片同一判据）。 */
function isConfigured(p: ProviderInfo): boolean {
  if (p.is_custom && p.base_url) return true;
  if (p.require_api_key === false) return true;
  if (p.require_api_key && p.api_key) return true;
  return false;
}

/**
 * 未就绪提供商的紧凑磁贴网格（档 A-3，2026-12-26 拍板）。
 *
 * 历史：未就绪提供商与可用提供商一样各占一张大卡片，内置提供商一多，
 * 页面被"没配置的东西"撑得老长（对照 QwenPaw 新版：不可用提供商压缩成
 * 图标磁贴，一行 6-8 个）。现：一行小磁贴，点击直接弹配置；自定义提供商
 * 保留删除入口。modal 全网格共享一个实例（不再每卡两个）。
 */
export const UnreadyProviderTiles = React.memo(function UnreadyProviderTiles({
  providers,
  activeModels,
  onSaved,
}: UnreadyProviderTilesProps) {
  const { t } = useTranslation();
  const { message } = useAppMessage();
  // 共享 modal 单例：editing = 正在配置提供商，managing = 正在管模型。
  const [editing, setEditing] = useState<ProviderInfo | null>(null);
  const [managing, setManaging] = useState<ProviderInfo | null>(null);

  const handleDelete = (e: React.MouseEvent, provider: ProviderInfo) => {
    e.stopPropagation();
    Modal.confirm({
      title: t("models.deleteProvider"),
      content: t("models.deleteProviderConfirm", { name: provider.name }),
      okText: t("common.delete"),
      okButtonProps: { danger: true },
      cancelText: t("models.cancel"),
      onOk: async () => {
        try {
          await api.deleteProvider(provider.id);
          message.success(t("models.providerDeleted", { name: provider.name }));
          onSaved();
        } catch (error) {
          const errMsg =
            error instanceof Error
              ? error.message
              : t("models.providerDeleteFailed");
          message.error(errMsg);
        }
      },
    });
  };

  return (
    <div className={styles.providerTiles}>
      {providers.map((provider) => {
        const configured = isConfigured(provider);
        const hasModels = (provider.models?.length ?? 0) > 0;
        return (
          <div
            key={provider.id}
            className={styles.providerTile}
            role="button"
            tabIndex={0}
            title={
              hasModels
                ? t("models.modelsCount", { count: provider.models.length })
                : t("models.noModels")
            }
            onClick={() => setEditing(provider)}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") setEditing(provider);
            }}
          >
            <ProviderIcon providerId={provider.id} size={22} />
            <span className={styles.providerTileName}>
              {provider.name}
            </span>
            <span
              className={
                configured ? styles.providerTileTagWarn : styles.providerTileTag
              }
            >
              {hasModels
                ? t("models.tileNoModels")
                : t("models.tileNotConfigured")}
            </span>
            <AppstoreOutlined
              className={styles.providerTileAction}
              aria-label={t("models.manageModels")}
              onClick={(e) => {
                e.stopPropagation();
                setManaging(provider);
              }}
            />
            {provider.is_custom && (
              <CloseOutlined
                className={styles.providerTileDelete}
                onClick={(e) => handleDelete(e, provider)}
              />
            )}
          </div>
        );
      })}

      {editing && (
        <ProviderConfigModal
          provider={editing}
          activeModels={activeModels}
          open={!!editing}
          onClose={() => setEditing(null)}
          onSaved={onSaved}
        />
      )}
      {managing && (
        <ModelManageModal
          provider={managing}
          open={!!managing}
          onClose={() => setManaging(null)}
          onSaved={onSaved}
        />
      )}
    </div>
  );
});