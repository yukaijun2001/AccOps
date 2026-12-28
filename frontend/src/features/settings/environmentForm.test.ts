import { describe, expect, it } from 'vitest'
import type { Environment } from '@/api/environment'
import { environmentChanges, environmentFields } from './environmentForm'

const saved: Environment = {
  docker: false,
  desktop: false,
  database_configured: true,
  secret_key_configured: true,
  oauth_client_secret_configured: true,
  host: '127.0.0.1',
  port: 17893,
  frontend_port: 17894,
  token_expire_minutes: 480,
  cors_origins: ['http://localhost:17894', 'http://127.0.0.1:17894'],
  oauth_client_id: 'client',
  restart_required: true,
}

describe('environmentChanges', () => {
  const fields = environmentFields(saved)

  it('only updates the published port when Compose manages the network and PostgreSQL', () => {
    const docker = { ...saved, docker: true }
    expect(environmentFields(docker).database_url).toEqual('postgres:5432/accops')
    expect(environmentChanges(docker, environmentFields(docker))).toEqual({})
    expect(environmentChanges(docker, {
      ...fields, host: '0.0.0.0', port: 7000, frontend_port: 9000, database_url: 'postgresql://localhost/other',
    })).toEqual({ frontend_port: 9000 })
  })

  it('omits untouched fields including secrets and read-only status', () => {
    expect(environmentChanges(saved, fields)).toEqual({})
    expect(environmentChanges(saved, {
      ...fields, frontend_port: 4000, database_url: ' ', cors_origins: saved.cors_origins.join(', '),
    })).toEqual({ frontend_port: 4000 })
  })

  it('requires explicit clearing of an existing secret', () => {
    expect(environmentChanges(saved, { ...fields, clear_oauth_secret: true })).toEqual({ oauth_client_secret: '' })
  })

  it('accepts multiple origins and allows resetting defaults', () => {
    expect(environmentChanges(saved, { ...fields, cors_origins: 'https://a.test, \n https://b.test' }))
      .toEqual({ cors_origins: ['https://a.test', 'https://b.test'] })
    expect(environmentChanges(saved, { ...fields, cors_origins: '' })).toEqual({ cors_origins: [] })
  })

  it('desktop mode only submits editable login and OAuth settings', () => {
    const desktop: Environment = {
      ...saved,
      desktop: true,
      host: '127.0.0.1',
      port: 43210,
      frontend_port: 43210,
      cors_origins: [],
    }
    expect(environmentChanges(desktop, {
      ...environmentFields(desktop),
      host: '0.0.0.0',
      port: 12345,
      frontend_port: 23456,
      cors_origins: 'https://ignored.test',
      database_url: 'postgresql://ignored',
      secret_key: 'ignored-signing-value-that-is-long-enough',
      token_expire_minutes: 720,
      oauth_client_id: 'desktop-client',
      oauth_client_secret: 'desktop-client-secret',
    })).toEqual({
      token_expire_minutes: 720,
      oauth_client_id: 'desktop-client',
      oauth_client_secret: 'desktop-client-secret',
    })
  })
})
