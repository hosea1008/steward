/** Timing-only events for the private, one-turn real console JSON subprocess. */
import type { Context } from '@deepseek-ai/cordis'
import { isAgentLoopRequest } from '@deepseek-ai/dsh-llm'

export const name = 'steward-real-inference-timing'
export const inject = ['llm']

/** Observe each main loop stream, including retries, without copying prompts or chunks.
 * @param ctx - The recording turn's profile context.
 */
export function apply(ctx: Context): void {
  let sequence = 0
  ctx.on('llm/stream', async function* (request, next) {
    if (request.purpose || !isAgentLoopRequest(request)) {
      yield* next()
      return
    }
    const attempt = ++sequence
    const emit = (status: string) => {
      process.stdout.write(JSON.stringify({
        type: 'steward_inference', attempt, status, time_ms: Date.now(),
      }) + '\n')
    }
    emit('start')
    let status = 'incomplete'
    try {
      for await (const chunk of next()) {
        if (chunk.type === 'finish') {
          const kind = chunk.reason.kind
          status = kind === 'error' || kind === 'aborted' ? kind : 'completed'
        }
        yield chunk
      }
    } catch (error) {
      status = 'error'
      throw error
    } finally {
      emit(request.signal?.aborted ? 'aborted' : status)
    }
  })
}
