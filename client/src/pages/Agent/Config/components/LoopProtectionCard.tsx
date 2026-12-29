import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Button,
  Card,
  Collapse,
  InputNumber,
  Radio,
  Space,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { useTranslation } from "react-i18next";
import { governanceApi } from "@/api/modules/governance";
import styles from "../index.module.less";

const { Text } = Typography;

/** 旋钮元数据：[hub 键全名, i18n 标签键, sources 键, i18n 白话说明键, 步进] */
type FieldMeta = [string, string, string, string, number];

/** 主区按「症状」分组（波次2，2026-12-26）：用户带着问题来找开关，
 *  不是带着闸码来——组名说症状，旋钮说人话。 */
const GROUPS: Array<{ groupKey: string; fields: FieldMeta[] }> = [
  {
    // 干太少就想收工：波次1 自检闸 + 空转续跑
    groupKey: "grpStopEarly",
    fields: [
      ["loop_gate_prestop_max", "prestopMax", "prestop_max", "descPrestopMax", 1],
      ["loop_gate_empty_streak", "emptyStreak", "empty_streak", "descEmptyStreak", 1],
    ],
  },
  {
    // 打转了/重复同一动作
    groupKey: "grpLoop",
    fields: [
      ["loop_gate_exact_dedup", "exactDedup", "dedup", "descDedup", 1],
      ["loop_gate_cycle_hint", "cycleHint", "cycle_hint", "descCycleHint", 1],
      ["loop_gate_cycle_exit", "cycleExit", "cycle_exit", "descCycleExit", 1],
      ["loop_gate_loop_protection", "loopProtection", "loop_protection", "descLoopProtection", 1],
      ["loop_gate_session_warn", "sessionWarn", "session_warn", "descSessionWarn", 1],
    ],
  },
  {
    // 步数太多/烧太多
    groupKey: "grpBudget",
    fields: [
      ["loop_gate_round_budget", "roundBudget", "round_budget", "descRoundBudget", 1],
    ],
  },
  {
    // 失败重试
    groupKey: "grpFail",
    fields: [
      ["loop_gate_fail_streak", "failStreak", "fail_streak", "descFailStreak", 1],
      ["loop_gate_fail_cooldown_s", "failCooldown", "fail_cooldown_s", "descFailCooldown", 5],
    ],
  },
];

/** 折叠高级区：不常动、动了要能对上下游语义的旋钮。 */
const ADVANCED_FIELDS: FieldMeta[] = [
  ["loop_gate_dup_global", "dupGlobal", "dup_global", "descDupGlobal", 1],
  ["loop_gate_stagnant", "stagnationSimilarity", "stagnation_similarity", "descStagnationSimilarity", 1],
  ["loop_gate_force_exit", "stagnationForceExit", "stagnation_force_exit", "descStagnationForceExit", 1],
];

/** 生效来源层徽标：hub=页面保存过 / env=容器环境变量 / default=内置默认。
 *  三层继承下"我改了怎么没生效"先看这个——页面存的值被 env 压住时，
 *  徽标显示 env，一眼定位该去查哪层。（波次2：对面没有的能力） */
const SOURCE_TAG: Record<string, { color: string; labelKey: string }> = {
  hub: { color: "blue", labelKey: "srcHub" },
  env: { color: "orange", labelKey: "srcEnv" },
  default: { color: "default", labelKey: "srcDefault" },
};

/** 防提前收工自检三态（D1 拍板：默认 shadow 起步攒灰度数据）。 */
const PRESTOP_MODES: Array<[string, string]> = [
  ["off", "prestopOff"],
  ["shadow", "prestopShadow"],
  ["enforce", "prestopEnforce"],
];

/** 完成度哨兵三态（自称完成却继续调写操作）。 */
const STOP_PHRASE_MODES: Array<[string, string]> = [
  ["off", "spOff"],
  ["shadow", "spShadow"],
  ["enforce", "spEnforce"],
];

/** 预设模板（波次2）：一键填值仍可微调。数值对齐后端 DEFAULTS 真值，
 *  「严格交付」收紧续跑与循环闸、「宽松探索」放宽探索型会话。 */
const PRESETS: Array<{ key: string; values: Record<string, number | string> }> = [
  {
    key: "presetStandard",
    values: {
      loop_gate_prestop_mode: "shadow",
      loop_gate_prestop_max: 2,
      loop_gate_empty_streak: 2,
      loop_gate_exact_dedup: 2,
      loop_gate_cycle_hint: 2,
      loop_gate_cycle_exit: 4,
      loop_gate_loop_protection: 0,
      loop_gate_session_warn: 10,
      loop_gate_round_budget: 0,
      loop_gate_fail_streak: 2,
      loop_gate_fail_cooldown_s: 60,
      loop_gate_dup_global: 3,
      loop_gate_stagnant: 5,
      loop_gate_force_exit: 15,
      loop_gate_stop_phrase_mode: "off",
    },
  },
  {
    key: "presetStrict",
    values: {
      loop_gate_prestop_mode: "enforce",
      loop_gate_prestop_max: 3,
      loop_gate_empty_streak: 3,
      loop_gate_exact_dedup: 2,
      loop_gate_cycle_hint: 1,
      loop_gate_cycle_exit: 3,
      loop_gate_loop_protection: 3,
      loop_gate_session_warn: 8,
      loop_gate_round_budget: 25,
      loop_gate_fail_streak: 2,
      loop_gate_fail_cooldown_s: 60,
      loop_gate_dup_global: 3,
      loop_gate_stagnant: 4,
      loop_gate_force_exit: 12,
      loop_gate_stop_phrase_mode: "shadow",
    },
  },
  {
    key: "presetRelaxed",
    values: {
      loop_gate_prestop_mode: "off",
      loop_gate_prestop_max: 2,
      loop_gate_empty_streak: 4,
      loop_gate_exact_dedup: 3,
      loop_gate_cycle_hint: 3,
      loop_gate_cycle_exit: 6,
      loop_gate_loop_protection: 0,
      loop_gate_session_warn: 20,
      loop_gate_round_budget: 50,
      loop_gate_fail_streak: 3,
      loop_gate_fail_cooldown_s: 30,
      loop_gate_dup_global: 5,
      loop_gate_stagnant: 7,
      loop_gate_force_exit: 20,
      loop_gate_stop_phrase_mode: "off",
    },
  },
];

/** 后端 GET /decisions/loop-gates 的 API 字段名 → hub 键名。 */
const API_TO_HUB: Record<string, string> = {
  dedup: "loop_gate_exact_dedup",
  empty_streak: "loop_gate_empty_streak",
  session_warn: "loop_gate_session_warn",
  cycle_hint: "loop_gate_cycle_hint",
  cycle_exit: "loop_gate_cycle_exit",
  loop_protection: "loop_gate_loop_protection",
  round_budget: "loop_gate_round_budget",
  fail_streak: "loop_gate_fail_streak",
  fail_cooldown_s: "loop_gate_fail_cooldown_s",
  dup_global: "loop_gate_dup_global",
  stagnation_similarity: "loop_gate_stagnant",
  stagnation_force_exit: "loop_gate_force_exit",
  prestop_mode: "loop_gate_prestop_mode",
  prestop_max: "loop_gate_prestop_max",
  stop_phrase_mode: "loop_gate_stop_phrase_mode",
};

function toForm(th: Record<string, unknown>): Record<string, number | string> {
  const form: Record<string, number | string> = {};
  for (const [api, hub] of Object.entries(API_TO_HUB)) {
    const v = th?.[api];
    if (v === undefined || v === null) continue;
    form[hub] =
      hub.endsWith("_mode") ? String(v) : Number(v);
  }
  return form;
}

/**
 * 循环保护卡（设置 > 运行配置）。波次2 产品化（2026-12-26）：
 * 按症状分组 + 折叠高级区 + 生效来源层徽标 + 预设模板 + 决策模型打标。
 *
 * 读写走治理配置 hub 链（/decisions/config，保存即生效无需重启）；
 * 与本页 Form（agent 配置）完全解耦——独立拉数、独立保存、独立提示。
 */
export function LoopProtectionCard() {
  const { t } = useTranslation();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState<Record<string, number | string>>({});
  const [sources, setSources] = useState<Record<string, string>>({});

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const res = await governanceApi.loopGates(1, 1);
        if (!alive) return;
        // enabled 后端给的是阈值现状对象（LoopGateThresholds 全字段）
        const th =
          res?.enabled && typeof res.enabled === "object" ? res.enabled : {};
        setForm(toForm(th as Record<string, unknown>));
        setSources(
          th.sources && typeof th.sources === "object" ? th.sources : {},
        );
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
        message.success(
          t("agentConfig.loopProtection.saved", "已保存，立即生效"),
        );
      }
    } catch (e) {
      message.error(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  }, [form, t]);

  /** 字段标签 + 来源徽标 + 决策模型打标（sources 缺席不渲染，不编数）。 */
  const renderLabel = (
    labelKey: string,
    sourceKey: string,
    descKey?: string,
    usesJudge = false,
  ) => {
    const src = sources[sourceKey];
    const tag = src ? SOURCE_TAG[src] : undefined;
    return (
      <Text style={{ fontSize: 12 }} type="secondary">
        {descKey ? (
          <Tooltip title={t(`agentConfig.loopProtection.${descKey}`)}>
            <span style={{ borderBottom: "1px dashed #d9d9d9", cursor: "help" }}>
              {t(`agentConfig.loopProtection.${labelKey}`)}
            </span>
          </Tooltip>
        ) : (
          t(`agentConfig.loopProtection.${labelKey}`)
        )}
        {usesJudge ? (
          <Tooltip title={t("agentConfig.loopProtection.judgeHint")}>
            <Tag color="purple" style={{ marginLeft: 6, fontSize: 10, lineHeight: "16px" }}>
              {t("agentConfig.loopProtection.usesJudge")}
            </Tag>
          </Tooltip>
        ) : null}
        {tag ? (
          <Tooltip title={t("agentConfig.loopProtection.srcHint")}>
            <Tag
              color={tag.color}
              style={{ marginLeft: 6, fontSize: 10, lineHeight: "16px" }}
            >
              {t(`agentConfig.loopProtection.${tag.labelKey}`)}
            </Tag>
          </Tooltip>
        ) : null}
      </Text>
    );
  };

  const renderField = useCallback(
    ([hubKey, labelKey, sourceKey, descKey, step]: FieldMeta) => (
      <div key={hubKey} style={{ width: 220 }}>
        {renderLabel(labelKey, sourceKey, descKey)}
        <InputNumber
          style={{ width: "100%", marginTop: 4 }}
          min={0}
          max={9999}
          step={step}
          value={form[hubKey] as number}
          data-testid={`thr-${hubKey}`}
          onChange={(v) =>
            setForm((f) => ({ ...f, [hubKey]: Number(v ?? 0) }))
          }
        />
      </div>
    ),
    // renderLabel 依赖 t/sources；form 只读取当前值
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [form, sources, t],
  );

  const presetButtons = useMemo(
    () =>
      PRESETS.map((p) => (
        <Button
          key={p.key}
          size="small"
          data-testid={`preset-${p.key}`}
          onClick={() => {
            setForm((f) => ({ ...f, ...p.values }));
            message.info(t("agentConfig.loopProtection.presetApplied"));
          }}
        >
          {t(`agentConfig.loopProtection.${p.key}`)}
        </Button>
      )),
    [t],
  );

  return (
    <Card
      className={styles.formCard}
      title={t("agentConfig.loopProtectionTitle")}
      loading={loading}
    >
      {/* 预设模板：一键填值仍可微调 */}
      <Space size={8} wrap style={{ marginBottom: 12 }}>
        <Text style={{ fontSize: 12 }} type="secondary">
          {t("agentConfig.loopProtection.presetHint")}
        </Text>
        {presetButtons}
      </Space>

      {/* 防提前收工自检（波次1 主角，放最显眼处） */}
      <div style={{ marginBottom: 16 }}>
        {renderLabel("prestopMode", "prestop_mode", "descPrestopMode", true)}
        <div style={{ marginTop: 4 }}>
          <Radio.Group
            value={String(form.loop_gate_prestop_mode ?? "shadow")}
            data-testid="sel-prestop-mode"
            onChange={(e) =>
              setForm((f) => ({
                ...f,
                loop_gate_prestop_mode: String(e.target.value),
              }))
            }
          >
            {PRESTOP_MODES.map(([mode, labelKey]) => (
              <Radio.Button key={mode} value={mode}>
                {t(`agentConfig.loopProtection.${labelKey}`)}
              </Radio.Button>
            ))}
          </Radio.Group>
        </div>
      </div>

      {/* 主区：按症状分组 */}
      {GROUPS.map((g) => (
        <div key={g.groupKey} style={{ marginBottom: 12 }}>
          <Text strong style={{ fontSize: 12 }}>
            {t(`agentConfig.loopProtection.${g.groupKey}`)}
          </Text>
          <Space size={16} wrap style={{ marginTop: 4 }}>
            {g.fields.map(renderField)}
          </Space>
        </div>
      ))}

      {/* 折叠高级区（默认收起） */}
      <Collapse
        ghost
        size="small"
        style={{ margin: "4px 0" }}
        items={[
          {
            key: "advanced",
            label: (
              <Text style={{ fontSize: 12 }} type="secondary">
                {t("agentConfig.loopProtection.advancedTitle")}
              </Text>
            ),
            children: (
              <>
                <Space size={16} wrap>
                  {ADVANCED_FIELDS.map(renderField)}
                </Space>
                <div style={{ marginTop: 12 }}>
                  {renderLabel("stopPhraseMode", "stop_phrase_mode", "descStopPhraseMode")}
                  <div style={{ marginTop: 4 }}>
                    <Radio.Group
                      value={String(form.loop_gate_stop_phrase_mode ?? "off")}
                      data-testid="sel-stop-phrase-mode"
                      onChange={(e) =>
                        setForm((f) => ({
                          ...f,
                          loop_gate_stop_phrase_mode: String(e.target.value),
                        }))
                      }
                    >
                      {STOP_PHRASE_MODES.map(([mode, labelKey]) => (
                        <Radio.Button key={mode} value={mode}>
                          {t(`agentConfig.loopProtection.${labelKey}`)}
                        </Radio.Button>
                      ))}
                    </Radio.Group>
                  </div>
                </div>
              </>
            ),
          },
        ]}
      />

      <div style={{ marginTop: 8 }}>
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