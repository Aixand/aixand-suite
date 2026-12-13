import { useEffect, useState } from 'react'
import { Button } from 'bbb-design'
import type { AgentsModel } from '../agents/model'
import { AgentRequest, type AnswerValues } from './AgentRequest'
import type { ChatRequest } from './model'

type Approval = { childChatId: string; title: string; request: ChatRequest }

export function DelegatedApprovals({ chatId, connected, disabled, request, onAnswer, onOpenChat }: {
  chatId: string
  connected: boolean
  disabled: boolean
  request: AgentsModel['request']
  onAnswer: (childChatId: string, requestId: string, values: AnswerValues) => Promise<void>
  onOpenChat?: (chatId: string) => void
}) {
  const [approvals, setApprovals] = useState<Approval[]>([])
  useEffect(() => {
    if (!connected) return
    let stopped = false
    let timer: ReturnType<typeof setTimeout>
    async function refresh() {
      try {
        if (!document.hidden) {
          const result = await request<{ approvals: Approval[] }>('chat-delegated-approvals', { chatId })
          if (!stopped) setApprovals(result.approvals ?? [])
        }
      } catch {
        // A reconnect or temporarily unavailable owner will be retried.
      } finally {
        if (!stopped) timer = setTimeout(refresh, 5000)
      }
    }
    void refresh()
    return () => { stopped = true; clearTimeout(timer) }
  }, [chatId, connected, request])

  if (!approvals.length) return null
  return <section aria-label="Delegated worker approvals">
    {approvals.map(approval => <div key={`${approval.childChatId}:${approval.request.requestId}`}>
      <div className="command-request-heading">
        <strong>Delegated worker · {approval.title}</strong>
        {onOpenChat && <Button size="sm" variant="ghost" onPress={() => onOpenChat(approval.childChatId)}>Open worker chat</Button>}
      </div>
      <AgentRequest request={approval.request} disabled={disabled || !connected} onAnswer={async (id, values) => {
        try {
          await onAnswer(approval.childChatId, id, values)
          setApprovals(current => current.filter(row => row.childChatId !== approval.childChatId || row.request.requestId !== id))
        } catch {
          // The chat action presents the error. Keep the request available for retry.
        }
      }} />
    </div>)}
  </section>
}
