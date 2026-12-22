import { useCallback, useEffect, useState } from 'react';
import {
  Card,
  Button,
  Typography,
  Flex,
  App,
  Spin,
  Tag,
  Progress,
  Popconfirm,
  Switch,
  Tooltip,
  theme,
} from 'antd';
import {
  DeleteOutlined,
  DatabaseOutlined,
  ReloadOutlined,
  PoweroffOutlined,
  CheckCircleOutlined,
  ClockCircleOutlined,
} from '@ant-design/icons';
import axios from 'axios';
import {
  getStorageStats,
  cleanAllCaches,
  forceClearAllBrowsers,
  updateSettings,
  type StorageStats,
} from '@/api';
import {
  FIVE_GB,
  ONE_GB,
  formatBytes,
  formatCleanupSummary,
  getReclaimableBytes,
  getReclaimablePercent,
} from './storageUtils';

/** 把 API 错误映射为用户能看懂的中文提示 */
function describeApiError(err: unknown): string {
  if (axios.isAxiosError(err)) {
    const status = err.response?.status;
    const detail =
      typeof err.response?.data?.detail === 'string'
        ? err.response.data.detail
        : null;

    if (status === 404 || status === 405) {
      return '后端未加载新代码，请重启后端 (./stop.sh && ./start.sh)';
    }
    if (status === 401) return '认证已失效，请重新登录';
    if (!err.response) return '无法连接后端，请确认服务在运行';
    return detail ?? `服务端错误 (HTTP ${status})`;
  }
  if (err instanceof Error) return err.message;
  return '未知错误';
}

const { Text, Paragraph } = Typography;

function getSizeTagColor(totalBytes: number): string | undefined {
  if (totalBytes > FIVE_GB) return 'red';
  if (totalBytes > ONE_GB) return 'orange';
  return 'default';
}

function StorageStatsCard() {
  const { message } = App.useApp();
  const { token } = theme.useToken();
  const [storageStats, setStorageStats] = useState<StorageStats | null>(null);
  const [loading, setLoading] = useState(false);
  const [cleaning, setCleaning] = useState(false);
  const [forceClearing, setForceClearing] = useState(false);
  const [togglingAuto, setTogglingAuto] = useState(false);

  const fetchStats = useCallback(async () => {
    setLoading(true);
    try {
      const { data } = await getStorageStats();
      setStorageStats(data);
    } catch {
      message.error('获取存储信息失败');
    } finally {
      setLoading(false);
    }
  }, [message]);

  useEffect(() => {
    fetchStats();
  }, [fetchStats]);

  const handleToggleAutoClean = async (checked: boolean) => {
    setTogglingAuto(true);
    try {
      const { data } = await updateSettings({ auto_clean_storage: checked });
      setStorageStats((prev) =>
        prev ? { ...prev, auto_clean_enabled: data.auto_clean_storage } : prev,
      );
      message.success(
        data.auto_clean_storage
          ? '已开启自动存储清理（关窗后自动清缓存 + 后台定时巡检）'
          : '已暂停自动存储清理，仍可随时手动点击「立即清理」',
      );
    } catch (err) {
      message.error(`更新失败：${describeApiError(err)}`);
    } finally {
      setTogglingAuto(false);
    }
  };

  const handleCleanCaches = async () => {
    setCleaning(true);
    try {
      const { data } = await cleanAllCaches();
      const freedStr = formatBytes(data.freed_bytes);
      const parts: string[] = [];
      if (data.cleaned_count > 0) parts.push(`清理 ${data.cleaned_count} 个 profile`);
      if ((data.removed_orphans ?? 0) > 0) parts.push(`回收 ${data.removed_orphans} 个孤儿目录`);
      if ((data.cleaned_logs ?? 0) > 0) parts.push(`清理 ${data.cleaned_logs} 个过期日志`);
      const suffix = parts.length > 0 ? `，${parts.join('、')}` : '';
      message.success(`清理完成！释放 ${freedStr}${suffix}`);
      if (data.pruned_dead > 0) {
        message.info(`已剔除 ${data.pruned_dead} 个僵尸浏览器记录`);
      }
      if (data.skipped_running > 0) {
        message.info(`跳过 ${data.skipped_running} 个运行中的浏览器`);
      }
      void fetchStats();
    } catch (err) {
      message.error(`清理失败：${describeApiError(err)}`);
    } finally {
      setCleaning(false);
    }
  };

  const handleForceClearAll = async () => {
    setForceClearing(true);
    try {
      const { data } = await forceClearAllBrowsers();
      if (data.total === 0) {
        message.info('没有运行中的浏览器记录');
      } else {
        const killedHint =
          data.killed_pids.length > 0
            ? `，已 SIGTERM 终结 ${data.killed_pids.length} 个浏览器进程`
            : '';
        message.success(
          `已强制清空 ${data.total} 个浏览器记录 (存活 ${data.cleared_alive.length} / 僵尸 ${data.cleared_dead.length})${killedHint}`,
        );
      }
    } catch (err) {
      message.error(`强制清空失败：${describeApiError(err)}`);
    } finally {
      setForceClearing(false);
    }
  };

  const reclaimableBytes = getReclaimableBytes(storageStats);
  const reclaimablePercent = getReclaimablePercent(storageStats);
  const autoCleanEnabled = storageStats?.auto_clean_enabled ?? true;
  const cacheAndLogsBytes =
    (storageStats?.cleanable_bytes ?? 0) + (storageStats?.expired_logs_bytes ?? 0);

  return (
    <Card
      style={{ marginTop: 16 }}
      title={
        <Flex gap={8} align="center" wrap>
          <DatabaseOutlined />
          <span>存储清理</span>
          {storageStats && storageStats.total_bytes > 0 && (
            <Tag color={getSizeTagColor(storageStats.total_bytes)} style={{ margin: 0 }}>
              {formatBytes(storageStats.total_bytes)}
            </Tag>
          )}
          {storageStats && (
            <Tag
              color={autoCleanEnabled ? 'success' : 'default'}
              icon={autoCleanEnabled ? <CheckCircleOutlined /> : undefined}
              style={{ margin: 0 }}
            >
              {autoCleanEnabled ? '自动托管中' : '自动已关闭'}
            </Tag>
          )}
        </Flex>
      }
      extra={
        <Flex align="center" gap={12}>
          <Tooltip title="开启后：关闭浏览器自动清缓存，后台每 24 小时或超 500 MB 自动清理缓存、孤儿目录与 7 天前日志（保留登录态）">
            <Flex align="center" gap={6}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                自动清理
              </Text>
              <Switch
                size="small"
                checked={autoCleanEnabled}
                loading={togglingAuto}
                onChange={handleToggleAutoClean}
              />
            </Flex>
          </Tooltip>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            onClick={fetchStats}
            loading={loading}
          >
            刷新
          </Button>
        </Flex>
      }
    >
      {loading && !storageStats ? (
        <div style={{ textAlign: 'center', padding: '24px 0' }}>
          <Spin />
        </div>
      ) : storageStats ? (
        <div>
          <div
            style={{
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'flex-start',
              marginBottom: 16,
            }}
          >
            <div style={{ flex: 1 }}>
              <Text strong style={{ fontSize: 15 }}>
                浏览器 Profile 缓存与残留清理
              </Text>
              <Paragraph
                type="secondary"
                style={{ marginBottom: 0, marginTop: 4 }}
              >
                后台每 5 分钟自动清理僵尸浏览器；开启自动清理后，关闭浏览器会自动清理该
                Profile 缓存，并每 24 小时（或可释放空间超 500 MB）自动回收已删账号孤儿目录与
                7 天前日志，完整保留 Cookies 和登录态。
              </Paragraph>
            </div>
          </div>

          <Flex gap={24} wrap="wrap" align="center" style={{ marginBottom: 16 }}>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                Profile 数量
              </Text>
              <div>
                <Text strong style={{ fontSize: 20 }}>
                  {storageStats.profile_count}
                </Text>
              </div>
            </div>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                总占用
              </Text>
              <div>
                <Text strong style={{ fontSize: 20 }}>
                  {formatBytes(storageStats.total_bytes)}
                </Text>
              </div>
            </div>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                可清理缓存
              </Text>
              <div>
                <Text
                  strong
                  style={{
                    fontSize: 20,
                    color:
                      cacheAndLogsBytes > ONE_GB
                        ? token.colorError
                        : undefined,
                  }}
                >
                  {formatBytes(cacheAndLogsBytes)}
                </Text>
              </div>
            </div>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                孤儿目录
              </Text>
              <div>
                <Text
                  strong
                  style={{
                    fontSize: 20,
                    color:
                      storageStats.orphan_count > 0
                        ? token.colorWarning
                        : undefined,
                  }}
                >
                  {storageStats.orphan_count > 0
                    ? `${storageStats.orphan_count} 个 (${formatBytes(storageStats.orphan_bytes)})`
                    : '0'}
                </Text>
              </div>
            </div>
            {storageStats.total_bytes > 0 && (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  可释放占比
                </Text>
                <div>
                  <Progress
                    type="circle"
                    size={48}
                    percent={reclaimablePercent}
                    strokeColor={
                      reclaimableBytes > ONE_GB
                        ? token.colorError
                        : storageStats.orphan_count > 0
                          ? token.colorWarning
                          : token.colorPrimary
                    }
                  />
                </div>
              </div>
            )}
          </Flex>

          <div
            style={{
              marginBottom: 16,
              padding: '8px 12px',
              borderRadius: 8,
              background: token.colorFillAlter,
              border: `1px solid ${token.colorBorderSecondary}`,
            }}
          >
            <Flex align="center" gap={8} wrap>
              <ClockCircleOutlined style={{ color: token.colorTextSecondary }} />
              <Text type="secondary" style={{ fontSize: 12 }}>
                {storageStats.last_auto_clean
                  ? `上次清理：${formatCleanupSummary(storageStats.last_auto_clean)}`
                  : autoCleanEnabled
                    ? '后台自动巡检已就绪，将在浏览器关闭或定时巡检时自动释放无用缓存与孤儿目录'
                    : '自动清理已关闭，可随时点击下方「立即清理」手动释放空间'}
              </Text>
            </Flex>
          </div>

          <Flex gap={8} wrap="wrap">
            <Popconfirm
              title="确认立即清理存储？"
              description={`预计释放 ${formatBytes(reclaimableBytes)}（含 Chromium 缓存${storageStats.orphan_count > 0 ? `、${storageStats.orphan_count} 个已删账号孤儿目录` : ''}与过期日志）。运行中的浏览器会跳过，Cookies 和登录态不受影响。`}
              onConfirm={handleCleanCaches}
              okText="确认清理"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              placement="topRight"
            >
              <Button
                danger
                icon={<DeleteOutlined />}
                loading={cleaning}
                disabled={reclaimableBytes <= 0}
              >
                立即清理
              </Button>
            </Popconfirm>
            <Popconfirm
              title="确认强制关闭全部浏览器？"
              description="兜底方案：对存活浏览器发 SIGTERM 强制退出，并清空后端所有运行中记录。适用于桌面已关不掉、或后端记录与实际不一致的场景。"
              onConfirm={handleForceClearAll}
              okText="强制关闭"
              cancelText="取消"
              okButtonProps={{ danger: true }}
              placement="topRight"
            >
              <Button
                danger
                icon={<PoweroffOutlined />}
                loading={forceClearing}
              >
                强制关闭全部浏览器
              </Button>
            </Popconfirm>
          </Flex>
        </div>
      ) : (
        <Text type="secondary">无法获取存储信息</Text>
      )}
    </Card>
  );
}

export default StorageStatsCard;
