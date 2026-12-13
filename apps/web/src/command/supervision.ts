import type { Monitor } from './model'

export const supervisionActive = (monitor: Monitor) => !monitor.legacyReadOnly && !['completed', 'cancelled'].includes(monitor.state)
export const supervisionLabel = (monitor: Monitor) => monitor.legacyReadOnly ? 'Historical' : ({ scheduled: 'Supervising', running: 'Supervising', waiting: 'Supervising', needs_input: 'Needs you', paused: 'Paused', completed: 'Completed', cancelled: 'Stopped' }[monitor.state])
export const supervisionChat = (monitor: Monitor) => monitor.conversationChatId || monitor.sourceChatId || monitor.supervisorChatId
export const supervisionRoute = (monitor: Monitor) => supervisionChat(monitor)
  ? `chat/${supervisionChat(monitor)}/supervision/${monitor.id}` : `chat/supervision/${monitor.id}`
export const supervisionProject = (monitor: Monitor) => monitor.assignment?.kind === 'project' ? monitor.assignment.id : monitor.projectId

function bySupervisionPriority(a: Monitor, b: Monitor) {
  return Number(supervisionActive(b)) - Number(supervisionActive(a)) ||
    Number(b.state === 'needs_input') - Number(a.state === 'needs_input') || b.createdAt - a.createdAt
}

export function chatSupervision(monitors: Monitor[], chatId?: string) {
  return chatId ? monitors.filter(monitor => supervisionChat(monitor) === chatId || monitor.supervisorChatId === chatId)
    .sort(bySupervisionPriority) : []
}

export function projectSupervision(monitors: Monitor[], projectId: string) {
  return monitors.filter(monitor => supervisionProject(monitor) === projectId).sort(bySupervisionPriority)
}
