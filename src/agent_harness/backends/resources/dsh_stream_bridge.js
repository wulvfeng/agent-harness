// 由 CodeForge 流式桥接注入的 dsh 启动期插件（经 --patch 加载）。
// 作用：把 dsh 运行时的实时文本增量（agent/assistant-stream）桥接成 SDK JSON-RPC
// 通知。dsh 官方 Python SDK 的 sdk profile 不转发该瞬态帧，故在启动期通过
// --patch 注入本插件；事件类型为平台私有名，Python 侧映射为流式增量。
export const name = 'codeforge-assistant-stream-bridge'

export function apply(ctx) {
  // attemptId -> {turn, step}：chunk 帧本身不带 turn/step，由 start 帧补记
  const attempts = new Map()
  const send = (sessionId, text, meta) => {
    try {
      const line = JSON.stringify({
        jsonrpc: '2.0',
        method: 'session.event',
        params: {
          sessionId,
          event: {
            type: 'codeforge/assistant-chunk',
            data: {
              text,
              turn: meta.turn,
              step: meta.step,
              attemptId: meta.attemptId,
              index: meta.index,
            },
          },
        },
      })
      process.stdout.write(line + '\n')
    } catch {
      // 桥接失败不影响本轮：step 结束时 SDK 仍会下发完整 assistant/message
    }
  }
  ctx.on('agent/assistant-stream', (payload) => {
    try {
      const agent = payload && payload.agent
      const frame = payload && payload.frame
      const session = agent && agent.session
      if (!frame || !session || session.id === undefined || session.id === null) return
      const attemptId = String(frame.attemptId || '')
      if (frame.type === 'start') {
        attempts.set(attemptId, { turn: frame.turn, step: frame.step })
        return
      }
      if (frame.type === 'end') {
        attempts.delete(attemptId)
        return
      }
      if (frame.type !== 'chunk') return
      const chunk = frame.chunk
      if (!chunk || chunk.type !== 'text-delta') return
      const text = typeof chunk.text === 'string' ? chunk.text : ''
      if (!text) return
      const meta = attempts.get(attemptId) || {}
      send(String(session.id), text, {
        turn: meta.turn,
        step: meta.step,
        attemptId,
        index: frame.index,
      })
    } catch {
      // 单帧异常不影响对话
    }
  })
}
