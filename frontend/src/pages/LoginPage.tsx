import { useState } from 'react';
import { Alert, App, Button, Form, Input, Spin, Typography } from 'antd';
import { ArrowRightOutlined, LockOutlined, ReloadOutlined } from '@ant-design/icons';
import { checkSetup, setupPassword, login } from '@/api/auth';
import { useEnvironment } from '@/features/settings/useEnvironment';
import { getErrorMessage, getHttpStatus } from '@/utils/http';
import './LoginPage.css';

interface LoginPageProps {
  onLoginSuccess: (token: string) => void;
}

interface LoginValues {
  password: string;
  confirm?: string;
}

async function loadSetup(signal: AbortSignal) {
  const { data } = await checkSetup(signal);
  // 无效响应不等于还未设置密码，不能退回初始化表单。
  if (typeof data?.has_password !== 'boolean') throw new Error('无法读取初始化状态');
  return { data: data.has_password };
}

export default function LoginPage({ onLoginSuccess }: LoginPageProps) {
  const { message } = App.useApp();
  const { data: hasPassword, error, retry } = useEnvironment(loadSetup);
  const [loading, setLoading] = useState(false);
  const [submitError, setSubmitError] = useState('');

  async function handleSubmit(values: LoginValues) {
    if (loading || hasPassword === undefined) return;
    setLoading(true);
    setSubmitError('');
    try {
      const { data } = hasPassword
        ? await login(values.password)
        : await setupPassword(values.password, values.confirm ?? '');
      localStorage.setItem('token', data.access_token);
      message.success(hasPassword ? '登录成功' : '密码设置成功');
      onLoginSuccess(data.access_token);
    } catch (err) {
      setSubmitError(getHttpStatus(err) === 401 ? '主密码不正确，请重新输入。' : getErrorMessage(err, '操作失败，请稍后重试。'));
    } finally {
      setLoading(false);
    }
  }

  return (
    <main className="login-container">
      <section className="login-box" aria-label="AccOps 登录">
        <div className="login-brand">
          <img src="/logo-64.png" width={36} height={36} alt="" /> AccOps
        </div>
        {error ? (
          <div role="alert">
            <h1>无法连接服务</h1>
            <p>未能读取登录设置。请检查服务是否已启动，然后重新连接。</p>
            <Button block size="large" icon={<ReloadOutlined />} onClick={retry}>重新连接</Button>
          </div>
        ) : hasPassword === undefined ? (
          <div className="login-loading" role="status"><Spin delay={120} />正在连接服务…</div>
        ) : (
          <>
            <h1>{hasPassword ? '欢迎回来' : '设置主密码'}</h1>
            <p>{hasPassword ? '输入主密码，解锁工作台。' : '首次使用，请设置至少 6 位的主密码。'}</p>
            <Form<LoginValues> layout="vertical" size="large" requiredMark={false} disabled={loading}
              onFinish={handleSubmit} onValuesChange={() => setSubmitError('')}>
              <Form.Item label="主密码" name="password" rules={[
                { required: true, message: '请输入主密码' },
                { min: 6, message: '密码长度至少 6 位' },
              ]}>
                <Input.Password prefix={<LockOutlined />} placeholder="输入主密码"
                  autoComplete={hasPassword ? 'current-password' : 'new-password'} />
              </Form.Item>
              {!hasPassword && (
                <Form.Item label="确认主密码" name="confirm" dependencies={['password']} rules={[
                  { required: true, message: '请确认主密码' },
                  ({ getFieldValue }) => ({
                    validator: (_, value) => !value || getFieldValue('password') === value
                      ? Promise.resolve() : Promise.reject(new Error('两次密码不一致')),
                  }),
                ]}>
                  <Input.Password prefix={<LockOutlined />} placeholder="再次输入主密码" autoComplete="new-password" />
                </Form.Item>
              )}
              {submitError && <Alert showIcon type="error" title={submitError} />}
              <Button type="primary" htmlType="submit" block loading={loading} aria-busy={loading}
                icon={<ArrowRightOutlined />} iconPlacement="end">
                {hasPassword ? (loading ? '正在解锁…' : '解锁工作台') : (loading ? '正在设置…' : '开始使用')}
              </Button>
            </Form>
            {!hasPassword && <Typography.Text type="secondary">请妥善保管主密码，下次登录时需要使用。</Typography.Text>}
          </>
        )}
      </section>
    </main>
  );
}
