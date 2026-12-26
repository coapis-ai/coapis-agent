import React, { useMemo, useState } from "react";
import { Select, Tooltip } from "antd";
import { MessageOutlined, DatabaseOutlined, SwapOutlined, AudioOutlined, EyeOutlined, ThunderboltOutlined } from "@ant-design/icons";
import { useTranslation } from "react-i18next";
import type { ProviderInfo } from "@/api/types";
import {
  DEFAULT_MODEL_SLOTS,
  SLOT_MODEL_TYPE,
  type DefaultSlot,
} from "../modelSlots";
import styles from "../../index.module.less";

type ModelType = DefaultSlot;

const TYPE_META: Array<{ type: ModelType; labelKey: string; icon: JSX.Element }> =
  [
    { type: "chat", labelKey: "models.chatModels", icon: <MessageOutlined /> },
    {
      type: "embedding",
      labelKey: "models.embeddingModels",
      icon: <DatabaseOutlined />,
    },
    { type: "rerank", labelKey: "models.rerankModels", icon: <SwapOutlined /> },
    { type: "audio", labelKey: "models.audioModels", icon: <AudioOutlined /> },
    { type: "vision", labelKey: "models.visionModels", icon: <EyeOutlined /> },
    // 第 6 个槽位：决策/判断模型（判官用）。与其余五个同权：可设置、可默认。
    { type: "decision", labelKey: "models.decisionModels", icon: <ThunderboltOutlined /> },
  ];

interface DefaultModelBarProps {
  defaultModels: Record<string, { providerId: string; modelId: string }>;
  providers: ProviderInfo[];
  /**
   * 档 A-1（2026-12-26 拍板）：槽位条从只读升级为可直接切换——每个槽位
   * 渲染一个下拉，选项来自已加载的 providers（零额外请求）。value=null
   * 表示清空槽位（目前只对 decision 开放，与 QwenPaw 版 resetOption 同款
   * 克制：其余槽位清空中断面大，维持表格「设为默认」单向设置）。
   */
  onSetDefault?: (
    slot: ModelType,
    value: { providerId: string; modelId: string } | null,
  ) => void;
}

/** 提供商是否已配好凭据（与 ConfiguredModelsSection/index.tsx 同一判据）。 */
function providerIsReady(p: ProviderInfo): boolean {
  if (p.is_custom && p.base_url) return true;
  if (p.require_api_key === false) return true;
  if (p.require_api_key && p.api_key) return true;
  return false;
}

/**
 * Default-model bar: one selectable chip per slot.
 *
 * 历史：只读展示条，改默认要滚到下方表格按「设为默认」（档 A 痛点 1）。
 * 现：chip 内嵌 Select 直接切换（QwenPaw GlobalModelDefaults 同款交互），
 * 表格按钮保留为第二条路径。选项按提供商分组、可搜索。
 */
export const DefaultModelBar = React.memo(function DefaultModelBar({
  defaultModels,
  providers,
  onSetDefault,
}: DefaultModelBarProps) {
  const { t } = useTranslation();
  const [savingSlot, setSavingSlot] = useState<string | null>(null);

  // 只把「已配好凭据且有模型」的提供商放进候选——选了不可用的模型等于
  // 把默认槽设成一个必定失败的值（后端 2026-11-09 起会拒绝并报错，前端
  // 不该让用户走到那一步）。
  const candidateProviders = useMemo(
    () => providers.filter((p) => providerIsReady(p) && (p.models?.length ?? 0) > 0),
    [providers],
  );

  const optionsBySlot = useMemo(() => {
    const map: Record<string, Array<{ label: string; options: Array<{ value: string; label: string }> }>> = {};
    for (const slot of DEFAULT_MODEL_SLOTS) {
      const wantType = SLOT_MODEL_TYPE[slot as DefaultSlot];
      const groups: Record<string, Array<{ value: string; label: string }>> = {};
      for (const p of candidateProviders) {
        for (const m of p.models ?? []) {
          if ((m.model_type || "chat") !== wantType) continue;
          (groups[p.name] ??= []).push({
            value: `${p.id}:${m.id}`,
            label: m.name,
          });
        }
      }
      map[slot] = Object.entries(groups).map(([label, options]) => ({
        label,
        options,
      }));
    }
    return map;
  }, [candidateProviders]);

  const handleChange = (slot: ModelType, combined: string | undefined) => {
    if (!onSetDefault) return;
    if (!combined) {
      // 仅 decision 槽开放 allowClear；这里兜底处理清空语义。
      onSetDefault(slot, null);
      return;
    }
    const idx = combined.indexOf(":");
    if (idx <= 0) return;
    setSavingSlot(slot);
    // setDefaultModel 在父组件里自带成功/失败提示与乐观更新；这里只借用
    // promise 生命周期转saving态。父组件回调不是 async，包装一层微任务。
    Promise.resolve(
      onSetDefault(slot, {
        providerId: combined.slice(0, idx),
        modelId: combined.slice(idx + 1),
      }),
    ).finally(() => setSavingSlot(null));
  };

  return (
    <section>
      <h2 className={styles.sectionTitle}>{t("models.defaultBarTitle")}</h2>
      <div className={styles.defaultModelBar}>
        {TYPE_META.map((meta) => {
          const value = defaultModels[meta.type];
          const key = value ? `${value.providerId}:${value.modelId}` : null;
          // 当前默认值是否还在候选里（提供商掉 key / 模型被删 → 失效态）。
          const invalid =
            !!key &&
            !optionsBySlot[meta.type]?.some((g) =>
              g.options.some((o) => o.value === key),
            );
          // 失效值不喂给 Select（否则会把 "provider:model" 原始串显示在
          // 框里）——置空走 placeholder 的失效提示，边框保持警示色。
          const selected = key && !invalid ? key : undefined;

          const chipClass = [
            styles.defaultModelChip,
            invalid ? styles.defaultModelChipInvalid : "",
          ]
            .filter(Boolean)
            .join(" ");

          return (
            <div key={meta.type} className={chipClass}>
              <span className={styles.defaultModelChipIcon}>
                {meta.icon}
              </span>
              <span className={styles.defaultModelChipLabel}>
                {t(meta.labelKey)}
              </span>
              {onSetDefault ? (
                <Select
                  className={styles.defaultModelChipSelect}
                  size="small"
                  variant="borderless"
                  style={{ flex: 1, minWidth: 0 }}
                  value={selected}
                  loading={savingSlot === meta.type}
                  options={optionsBySlot[meta.type]}
                  placeholder={
                    invalid ? t("models.invalidDefault") : t("models.notSet")
                  }
                  allowClear={meta.type === "decision"}
                  showSearch
                  optionFilterProp="label"
                  onChange={(v) => handleChange(meta.type, v)}
                  popupMatchSelectWidth={false}
                  notFoundContent={<span style={{ fontSize: 12 }}>{t("models.noCandidates")}</span>}
                />
              ) : (
                <Tooltip title={key ?? ""} placement="top">
                  <span
                    className={styles.defaultModelChipValue}
                    data-state={key ? "set" : invalid ? "invalid" : "unset"}
                  >
                    {key ?? t("models.notSet")}
                  </span>
                </Tooltip>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
});