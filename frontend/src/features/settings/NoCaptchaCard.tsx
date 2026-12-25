import { useEffect, useState } from 'react';
import { Alert, App, Button, Card, Flex, Input, Space, Switch, Tag, Typography } from 'antd';
import { RobotOutlined, SaveOutlined } from '@ant-design/icons';
import { updateSettings, type Settings } from '@/api/settings';

const { Text, Paragraph } = Typography;

interface NoCaptchaCardProps {
  settings: Settings | null;
  onSettingsUpdated: (settings: Settings) => void;
}

function NoCaptchaCard({ settings, onSettingsUpdated }: NoCaptchaCardProps) {
  const { message } = App.useApp();
  const [apiKey, setApiKey] = useState(settings?.nocaptcha_api_key || '');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setApiKey(settings?.nocaptcha_api_key || '');
  }, [settings?.nocaptcha_api_key]);

  if (!settings) {
    return null;
  }

  const persist = async (enabled: boolean, successMessage: string) => {
    const normalizedKey = apiKey.trim();
    setSaving(true);
    try {
      const { data } = await updateSettings({
        nocaptcha_enabled: enabled,
        nocaptcha_api_key: normalizedKey,
      });
      onSettingsUpdated(data);
      setApiKey(data.nocaptcha_api_key || '');
      message.success(successMessage);
    } catch {
      message.error('保存 noCaptcha 配置失败');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card
      style={{ marginTop: 16 }}
      title={
        <Space wrap>
          <RobotOutlined />
          <span>人机验证打码器</span>
          {settings.nocaptcha_enabled && <Tag color="green">已开启</Tag>}
          <Tag>noCaptcha</Tag>
        </Space>
      }
    >
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: 16,
        }}
      >
        <div>
          <Text strong style={{ fontSize: 15 }}>
            启用自动打码
          </Text>
          <Paragraph type="secondary" style={{ marginBottom: 0, marginTop: 4 }}>
            开启后遇到 Google reCAPTCHA 会调用 noCaptcha 自动通过并继续当前流程；
            调用失败时仍会保留浏览器并回退远程桌面人工接管。
          </Paragraph>
        </div>
        <Switch
          checked={settings.nocaptcha_enabled}
          onChange={(checked) => {
            void persist(
              checked,
              checked ? '人机验证自动打码已开启' : '自动打码已关闭，已恢复人工接管',
            );
          }}
          loading={saving}
          aria-label="启用 noCaptcha 自动打码"
        />
      </div>

      <Flex gap={12} wrap align="flex-end" style={{ marginTop: 16 }}>
        <div style={{ flex: 1, minWidth: 260 }}>
          <Text type="secondary" style={{ fontSize: 12 }}>
            User-Token
          </Text>
          <Input.Password
            placeholder="在 noCaptcha 用户中心获取 User-Token"
            value={apiKey}
            onChange={(event) => setApiKey(event.target.value)}
            onPressEnter={() => {
              void persist(settings.nocaptcha_enabled, 'noCaptcha User-Token 已保存');
            }}
            style={{ marginTop: 4 }}
            aria-label="noCaptcha User-Token"
          />
        </div>
        <Button
          type="primary"
          icon={<SaveOutlined />}
          loading={saving}
          onClick={() => {
            void persist(settings.nocaptcha_enabled, 'noCaptcha User-Token 已保存');
          }}
        >
          保存凭据
        </Button>
      </Flex>

      <Paragraph type="secondary" style={{ margin: '12px 0 0' }}>
        配置保存后即时生效，无需重启浏览器。关闭时保持原流程：
        自动化任务会保留浏览器并等待远程桌面人工完成验证。
        <a
          href="https://www.nocaptcha.io/docs/recaptcha"
          target="_blank"
          rel="noreferrer"
          style={{ marginLeft: 6 }}
        >
          查看 noCaptcha 接入文档
        </a>
      </Paragraph>

      {settings.nocaptcha_enabled && !apiKey.trim() && !settings.nocaptcha_api_key.trim() && (
        <Alert
          style={{ marginTop: 12 }}
          type="warning"
          showIcon
          message="尚未配置 User-Token"
          description="自动打码已开启，但缺少 noCaptcha User-Token；触发人机验证时会直接回退远程桌面人工接管。"
        />
      )}
    </Card>
  );
}

export default NoCaptchaCard;
