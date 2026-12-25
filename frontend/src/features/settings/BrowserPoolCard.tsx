import { useCallback, useEffect, useState } from 'react';
import {
  App,
  Button,
  Card,
  Col,
  Flex,
  InputNumber,
  Progress,
  Row,
  Spin,
  Tag,
  Typography,
  theme,
} from 'antd';
import {
  ClearOutlined,
  DashboardOutlined,
  ReloadOutlined,
  SaveOutlined,
} from '@ant-design/icons';

import {
  getBrowserPoolSummary,
  reclaimIdleBrowsers,
  updateSettings,
  type BrowserPoolSummary,
  type Settings,
} from '@/api';
import {
  formatMemoryUsageSummary,
  getMemoryPressureMeta,
} from '@/features/dashboard/dashboardUtils';
import { getErrorMessage } from '@/utils/http';

import {
  BROWSER_POOL_LIMITS,
  formatReclaimIdleMessage,
  normalizeBrowserPoolSettings,
  type BrowserPoolSettingsValues,
} from './browserPoolUtils';

const { Text, Paragraph } = Typography;

interface BrowserPoolCardProps {
  settings: Settings | null;
  onSettingsUpdated: (next: Settings) => void;
}

function BrowserPoolCard({ settings, onSettingsUpdated }: BrowserPoolCardProps) {
  const { message } = App.useApp();
  const { token } = theme.useToken();

  const [formValues, setFormValues] = useState<BrowserPoolSettingsValues>(() =>
    normalizeBrowserPoolSettings(settings),
  );
  const [pool, setPool] = useState<BrowserPoolSummary | null>(null);
  const [poolLoading, setPoolLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [reclaiming, setReclaiming] = useState(false);

  useEffect(() => {
    if (settings) {
      setFormValues(normalizeBrowserPoolSettings(settings));
    }
  }, [settings]);

  const fetchPool = useCallback(async () => {
    setPoolLoading(true);
    try {
      const { data } = await getBrowserPoolSummary();
      setPool(data);
    } catch {
      // 不阻断配置项编辑
    } finally {
      setPoolLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchPool();
  }, [fetchPool]);

  const handleSave = async () => {
    const normalized = normalizeBrowserPoolSettings(formValues);
    setFormValues(normalized);
    setSaving(true);
    try {
      const { data } = await updateSettings(normalized);
      onSettingsUpdated(data);
      message.success('浏览器并发与内存保护配置已保存');
      void fetchPool();
    } catch (err) {
      message.error(`保存失败：${getErrorMessage(err, '请稍后重试')}`);
    } finally {
      setSaving(false);
    }
  };

  const handleReclaimIdle = async () => {
    setReclaiming(true);
    try {
      const { data } = await reclaimIdleBrowsers();
      const feedback = formatReclaimIdleMessage(data);
      if (feedback.type === 'success') {
        message.success(feedback.text);
      } else {
        message.info(feedback.text);
      }
      void fetchPool();
    } catch (err) {
      message.error(`回收失败：${getErrorMessage(err, '请稍后重试')}`);
    } finally {
      setReclaiming(false);
    }
  };

  const memory = pool?.memory;
  const memorySummaryText = formatMemoryUsageSummary(memory);
  const pressureMeta = getMemoryPressureMeta(memory?.pressure_level);
  const memoryPercent = memory?.available
    ? Math.min(100, Math.max(0, Math.round(memory.usage_percent ?? 0)))
    : 0;
  const pressureStrokeColor =
    pressureMeta.tone === 'critical'
      ? token.colorError
      : pressureMeta.tone === 'high' || pressureMeta.tone === 'elevated'
        ? token.colorWarning
        : token.colorSuccess;

  const slotTagColor = !pool
    ? 'default'
    : pool.max_concurrent > 0 && pool.running_count >= pool.max_concurrent
      ? 'warning'
      : pool.running_count > 0
        ? 'processing'
        : 'default';

  return (
    <Card
      style={{ marginTop: 16 }}
      title={
        <Flex gap={8} align="center" wrap>
          <DashboardOutlined />
          <span>浏览器并发与内存保护</span>
          {pool && (
            <Tag color={slotTagColor} style={{ margin: 0 }}>
              运行 {pool.running_count}/
              {pool.max_concurrent > 0 ? pool.max_concurrent : '无上限'}
            </Tag>
          )}
          {memory?.available && (
            <Tag color={pressureMeta.color} style={{ margin: 0 }}>
              内存 {memoryPercent}% · {pressureMeta.label}
            </Tag>
          )}
        </Flex>
      }
      extra={
        <Button
          size="small"
          icon={<ReloadOutlined />}
          onClick={() => void fetchPool()}
          loading={poolLoading}
        >
          刷新状态
        </Button>
      }
    >
      <div>
        <Text strong style={{ fontSize: 15 }}>
          浏览器并发与自动回收策略
        </Text>
        <Paragraph type="secondary" style={{ marginBottom: 14, marginTop: 4 }}>
          浏览器并发默认不设上限，也可按需填写正整数限流；同时按空闲超时 / 单实例内存阈值
          自动保存 Cookies 后回收，防止容器因浏览器占用过高触发 OOM。
        </Paragraph>

        {/* 实时池与内存摘要条 */}
        <div
          style={{
            marginBottom: 16,
            padding: '10px 14px',
            borderRadius: 8,
            background: token.colorFillAlter,
            border: `1px solid ${token.colorBorderSecondary}`,
          }}
        >
          {poolLoading && !pool ? (
            <Flex align="center" gap={8}>
              <Spin size="small" />
              <Text type="secondary" style={{ fontSize: 12 }}>
                正在读取浏览器并发池与内存水位...
              </Text>
            </Flex>
          ) : pool ? (
            <Flex vertical gap={8}>
              <Flex justify="space-between" align="center" gap={12} wrap>
                <Flex align="center" gap={12} wrap>
                  <Text style={{ fontSize: 13 }}>
                    当前浏览器槽位：
                    <Text strong style={{ marginLeft: 4 }}>
                      {pool.running_count} /{' '}
                      {pool.max_concurrent > 0 ? pool.max_concurrent : '无上限'}
                    </Text>
                    {pool.launching_count > 0 ? (
                      <Text type="secondary" style={{ marginLeft: 6, fontSize: 12 }}>
                        (启动中 {pool.launching_count})
                      </Text>
                    ) : null}
                  </Text>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    忙碌 {pool.busy_count} · 待人工验证 {pool.waiting_manual_count} · 空闲{' '}
                    {pool.idle_count}
                  </Text>
                </Flex>
                {memorySummaryText ? (
                  <Flex align="center" gap={6}>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {memorySummaryText}
                    </Text>
                    <Tag color={pressureMeta.color} style={{ margin: 0, fontSize: 11 }}>
                      {pressureMeta.label}
                    </Tag>
                  </Flex>
                ) : (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    容器内存水位：当前环境未上报（Linux/Docker 环境自动采集）
                  </Text>
                )}
              </Flex>
              {memory?.available && (
                <Progress
                  percent={memoryPercent}
                  showInfo={false}
                  size={['100%', 6]}
                  strokeColor={pressureStrokeColor}
                  railColor={token.colorFillSecondary}
                  style={{ margin: 0 }}
                />
              )}
            </Flex>
          ) : (
            <Text type="secondary" style={{ fontSize: 12 }}>
              暂未获取到实时池状态，仍可修改并保存下方配置。
            </Text>
          )}
        </div>

        {/* 4 项数值配置 */}
        <Row gutter={[16, 14]}>
          <Col xs={24} sm={12}>
            <Text strong style={{ fontSize: 13 }}>
              最大并发浏览器数（0 = 无上限）
            </Text>
            <div style={{ marginTop: 6 }}>
              <InputNumber
                min={BROWSER_POOL_LIMITS.max_concurrent_browsers.min}
                max={BROWSER_POOL_LIMITS.max_concurrent_browsers.max ?? undefined}
                precision={0}
                addonAfter="个"
                style={{ width: '100%' }}
                aria-label="最大并发浏览器数"
                value={formValues.max_concurrent_browsers}
                onChange={(val) =>
                  setFormValues((prev) => ({
                    ...prev,
                    max_concurrent_browsers:
                      val ?? BROWSER_POOL_LIMITS.max_concurrent_browsers.defaultValue,
                  }))
                }
              />
            </div>
            <Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 4 }}>
              0 表示无上限；填写正整数时按该数值限流，不设最大可填值
            </Text>
          </Col>

          <Col xs={24} sm={12}>
            <Text strong style={{ fontSize: 13 }}>
              空闲自动回收时长
            </Text>
            <div style={{ marginTop: 6 }}>
              <InputNumber
                min={BROWSER_POOL_LIMITS.browser_idle_timeout_minutes.min}
                max={BROWSER_POOL_LIMITS.browser_idle_timeout_minutes.max}
                precision={0}
                addonAfter="分钟"
                style={{ width: '100%' }}
                aria-label="空闲自动回收时长"
                value={formValues.browser_idle_timeout_minutes}
                onChange={(val) =>
                  setFormValues((prev) => ({
                    ...prev,
                    browser_idle_timeout_minutes:
                      val ?? BROWSER_POOL_LIMITS.browser_idle_timeout_minutes.defaultValue,
                  }))
                }
              />
            </div>
            <Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 4 }}>
              无操作超时后先保存 Cookies 再关闭（范围 0~120，0 表示关闭）
            </Text>
          </Col>

          <Col xs={24} sm={12}>
            <Text strong style={{ fontSize: 13 }}>
              人工验证保护时长
            </Text>
            <div style={{ marginTop: 6 }}>
              <InputNumber
                min={BROWSER_POOL_LIMITS.browser_manual_wait_minutes.min}
                max={BROWSER_POOL_LIMITS.browser_manual_wait_minutes.max}
                precision={0}
                addonAfter="分钟"
                style={{ width: '100%' }}
                aria-label="人工验证保护时长"
                value={formValues.browser_manual_wait_minutes}
                onChange={(val) =>
                  setFormValues((prev) => ({
                    ...prev,
                    browser_manual_wait_minutes:
                      val ?? BROWSER_POOL_LIMITS.browser_manual_wait_minutes.defaultValue,
                  }))
                }
              />
            </div>
            <Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 4 }}>
              触发人机验证/人工接管后保护不被提前回收（范围 5~120）
            </Text>
          </Col>

          <Col xs={24} sm={12}>
            <Text strong style={{ fontSize: 13 }}>
              单浏览器内存回收阈值
            </Text>
            <div style={{ marginTop: 6 }}>
              <InputNumber
                min={BROWSER_POOL_LIMITS.browser_max_rss_mb.min}
                max={BROWSER_POOL_LIMITS.browser_max_rss_mb.max}
                step={100}
                precision={0}
                addonAfter="MB"
                style={{ width: '100%' }}
                aria-label="单浏览器内存回收阈值"
                value={formValues.browser_max_rss_mb}
                onChange={(val) =>
                  setFormValues((prev) => ({
                    ...prev,
                    browser_max_rss_mb:
                      val ?? BROWSER_POOL_LIMITS.browser_max_rss_mb.defaultValue,
                  }))
                }
              />
            </div>
            <Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 4 }}>
              空闲浏览器进程树实际内存（PSS/RSS）超阈值且空闲满 1 分钟后自动回收（范围 0~8192，0 表示关闭）
            </Text>
          </Col>
        </Row>

        <Flex justify="space-between" align="center" gap={8} wrap style={{ marginTop: 16 }}>
          <Button
            icon={<ClearOutlined />}
            loading={reclaiming}
            onClick={() => void handleReclaimIdle()}
          >
            立即回收空闲浏览器
          </Button>
          <Button
            type="primary"
            icon={<SaveOutlined />}
            loading={saving}
            onClick={() => void handleSave()}
          >
            保存并发与内存配置
          </Button>
        </Flex>
      </div>
    </Card>
  );
}

export default BrowserPoolCard;
