import { useCallback, useEffect, useState } from "react";
import { Button, Card, InputNumber, Space, Typography, message } from "antd";
import { useTranslation } from "react-i18next";
import { governanceApi } from "@/api/modules/governance";
import styles from "../index.module.less";

const { Text } = Typography;

/** L2 阈值旋钮清单：[hub 键全名, i18n key]。0 的语义随字段（不拦/沿用回退）。 */
const THR_FIELDS: Array<[string, string]> = [
  ["loop_gate_exact_dedup", "exactDedup"],
  ["loop_gate_empty_streak", "emptyStreak"],
  ["loop_gate_session_warn", "sessionWarn"],
  ["loop_gate_cycle_hint", "cycleHint"],
  ["loop_gate_cycle_exit", "cycleExit"],
  ["loop_gate_loop_protection", "loopProtection"],
];

/**
 * 循环保护阈值卡（设置 > 运行配置）。
 *
 * 读写走治理配置 hub 链（/decisions/config，保存即生效无需重启）；
 * 与本页 Form（agent 配置）完全解耦——独立拉数、独立保存、独立提示。
 */
export function LoopProtectionCard() {
  const { t } = useTranslation();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState<Record<string, number>>({});

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const res = await governanceApi.loopGates(1, 1);
        if (!alive) return;
        // enabled 后端给的是阈值现状对象（LoopGateThresholds 全字段）
        const th =
          res?.enabled && typeof res.enabled === "object" ? res.enabled : {};
        setForm({
          loop_gate_exact_dedup: Number(th.dedup ?? 2),
          loop_gate_empty_streak: Number(th.empty_streak ?? 2),
          loop_gate_session_warn: Number(th.session_warn ?? 10),
          loop_gate_cycle_hint: Number(th.cycle_hint ?? 2),
          loop_gate_cycle_exit: Number(th.cycle_exit ?? 4),
          loop_gate_loop_protection: Number(th.loop_protection ?? 0),
        });
      } catch {
        /* 拉取失败保持空表单，保存时后端自有校验 */
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  const save = useCallback(async () => {
    setSaving(true);
    try {
      const res = await governanceApi.putConfig(form);
      const ignored = (res as { ignored?: string[] } | null)?.ignored ?? [];
      if (ignored.length) {
        message.warning(
          t("agentConfig.loopProtection.ignored", "未识别项：") +
            ignored.join(", "),
        );
      } else {
        message.success(t("agentConfig.loopProtection.saved", "已保存，立即生效"));
      }
    } catch (e) {
      message.error(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  }, [form, t]);

  return (
    <Card
      className={styles.formCard}
      title={t("agentConfig.loopProtectionTitle")}
      loading={loading}
    >
      <Space size={16} wrap>
        {THR_FIELDS.map(([key, labelKey]) => (
          <div key={key} style={{ width: 220 }}>
            <Text style={{ fontSize: 12 }} type="secondary">
              {t(`agentConfig.loopProtection.${labelKey}`)}
            </Text>
            <InputNumber
              style={{ width: "100%", marginTop: 4 }}
              min={0}
              max={99}
              value={form[key]}
              data-testid={`thr-${key}`}
              onChange={(v) =>
                setForm((f) => ({ ...f, [key]: Number(v ?? 0) }))
              }
            />
          </div>
        ))}
      </Space>
      <div style={{ marginTop: 12 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {t(
            "agentConfig.loopProtection.hint",
            "0 = 不拦/沿用回退；「连续同工具」回退值 = 迭代上限的 60%。保存后立即生效，无需重启。",
          )}
        </Text>
      </div>
      <div style={{ marginTop: 12 }}>
        <Button type="primary" loading={saving} onClick={save}>
          {t("common.save")}
        </Button>
      </div>
    </Card>
  );
}