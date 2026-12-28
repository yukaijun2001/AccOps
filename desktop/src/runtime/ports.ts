import net from 'node:net'

export async function findAvailableLoopbackPort(exclude: Set<number> = new Set()): Promise<number> {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    const candidate = await new Promise<number>((resolve, reject) => {
      const server = net.createServer()
      server.unref()
      server.once('error', reject)
      server.listen({ host: '127.0.0.1', port: 0, exclusive: true }, () => {
        const address = server.address()
        if (typeof address === 'object' && address !== null) {
          const port = address.port
          server.close((error) => {
            if (error) {
              reject(error)
            } else {
              resolve(port)
            }
          })
          return
        }
        server.close(() => reject(new Error('无法分配本机端口')))
      })
    })
    if (!exclude.has(candidate)) {
      return candidate
    }
  }
  throw new Error('连续多次未能分配独立的本机端口')
}
