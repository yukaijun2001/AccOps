import { useState, type ReactNode } from 'react'
import { Alert, Button, Card, Flex, Form, Input, Result, Spin, Typography } from 'antd'
import { DatabaseOutlined, KeyOutlined } from '@ant-design/icons'
import { getEnvironmentStatus, setupEnvironment, type SetupRequest } from '@/api/environment'
import { getErrorMessage } from '@/utils/http'
import { useEnvironment } from './useEnvironment'

export default function EnvironmentGate({ children, onSetup }: { children: ReactNode; onSetup: () => void }) {
  const { data: status, setData, error, retry } = useEnvironment(getEnvironmentStatus)
  const [saving, setSaving] = useState(false)
  const [setupError, setSetupError] = useState('')

  if (status?.ready) return children

  async function submit(values: SetupRequest) {
    setSaving(true)
    setSetupError('')
    try {
      const { data } = await setupEnvironment({
        database_url: values.database_url?.trim() || undefined,
        recovery_code: values.recovery_code?.trim() || undefined,
      })
      if (data.ready) onSetup()
      setData(data)
    } catch (err) {
      setSetupError(getErrorMessage(err, '连接失败，请检查数据库地址和权限'))
    } finally {
      setSaving(false)
    }
  }

  const repair = status?.configured
  return (
    <Flex align="center" justify="center" style={{ minHeight: '100vh', padding: 20 }}>
      {error ? (
        <Result status="warning" title="无法读取服务状态" subTitle={error}
          extra={<Button type="primary" onClick={retry}>重新连接</Button>} />
      ) : !status ? <Spin size="large" /> : (
        <Card style={{ width: '100%', maxWidth: 500, padding: 8 }}>
          <Flex align="center" gap={14} style={{ marginBottom: 20 }}>
            <img src="/logo-64.png" alt="AccOps" width={48} height={48} />
            <div>
              <Typography.Text type="secondary">AccOps · {status.docker ? 'Docker Compose' : '本机配置'}</Typography.Text>
              <Typography.Title level={3} style={{ margin: 0 }}>
                {repair ? '修复数据库连接' : '连接 PostgreSQL'}
              </Typography.Title>
            </div>
          </Flex>
          {repair ? (
            <Alert type="warning" showIcon title={status.message || '无法连接已配置的数据库'}
              style={{ marginBottom: 20 }} />
          ) : (
            <Typography.Paragraph type="secondary">
              连接一个已创建的数据库。空库会自动建表，连接成功后即可设置主密码或登录。
            </Typography.Paragraph>
          )}
          <Form<SetupRequest> layout="vertical" onFinish={submit} disabled={saving} autoComplete="off">
            {repair && (
              <Form.Item label="恢复码" name="recovery_code" extra="输入本次运行 ./start.sh 时显示的恢复码。"
                rules={[{ required: true, whitespace: true, message: '请输入恢复码' }]}>
                <Input.Password prefix={<KeyOutlined />} autoComplete="one-time-code" />
              </Form.Item>
            )}
            {!status.docker && <Form.Item label="数据库连接地址" name="database_url"
              extra={repair ? '留空可重试原连接，填写新地址将替换原配置。' : '格式：postgresql://用户名:密码@主机:端口/数据库名'}
              rules={repair ? [] : [{ required: true, whitespace: true, message: '请输入数据库连接地址' }]}>
              <Input.Password prefix={<DatabaseOutlined />} placeholder="postgresql://…" autoComplete="new-password" />
            </Form.Item>}
            {setupError && <Alert type="error" showIcon title={setupError} style={{ marginBottom: 16 }} />}
            <Button type="primary" size="large" block htmlType="submit" loading={saving}>
              {repair ? '重新连接' : '保存并连接'}
            </Button>
            {setupError && <Button block type="link" onClick={() => { setSetupError(''); retry() }}>重新检测服务状态</Button>}
          </Form>
        </Card>
      )}
    </Flex>
  )
}
