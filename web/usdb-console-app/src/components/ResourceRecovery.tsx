import { useI18n } from '../i18n/provider'
import type { ResourceRecoveryInfo } from '../lib/types'

export function ResourceRecovery({ info }: { info: ResourceRecoveryInfo }) {
  const zh = useI18n().locale === 'zh-CN'
  const services = info.active_services
  const gb = (bytes: number) => (bytes / 1e9).toFixed(2) + ' GB'
  const advice = {
    RESOURCE_CAPACITY_INSUFFICIENT: zh ? '有效内存不足，请检查预留并恢复容量。' : 'Insufficient memory. Check reservations and restore capacity.',
    RESOURCE_TRANSITION_PENDING: zh ? '请先恢复原容量并完成上次资源切换。' : 'Restore the original capacity and finish the pending resource transition.',
    RESOURCE_INVENTORY_UNAVAILABLE: zh ? '无法确认容器状态，请检查 Docker。' : 'Container status unknown. Check Docker.',
    RESOURCE_PLAN_INVALID: zh ? '请检查自动预算和服务上限。' : 'Check the automatic budget and service limits.',
    RESOURCE_REBUDGET_REQUIRED: zh ? '需要重新分配内存。控制器受阻时，运行中的服务仍可能继续同步。' : 'Memory must be reallocated. Running services may still sync while the controller is blocked.',
  }
  const fits = info.reason === 'RESOURCE_REBUDGET_REQUIRED' && Array.isArray(services)
    && info.current_bytes >= 16_000_000_000 && info.current_bytes < info.recorded_bytes
    && info.action === (services.length ? 'stop_then_up' : 'up')
  return (
    <section role="alert" className="grid gap-2 rounded border border-amber-500 p-4 text-sm break-words">
      <strong>{zh ? '资源恢复' : 'Resource recovery'} · {advice[info.reason]}</strong>
      <p>{zh ? '原预算容量 → 当前有效内存' : 'Recorded → effective memory'} · {gb(info.recorded_bytes)} → {gb(info.current_bytes)}</p>
      <p>{zh ? '活动容器' : 'Active containers'} · {Array.isArray(services)
        ? services.join(', ') || (zh ? '无' : 'None') : (zh ? '未确认' : 'Unknown')}</p>
      {fits ? <>
        <p>{zh ? '请先在节点终端运行 usdb-node resources 复核预算。' : 'Verify the budget with usdb-node resources in the node terminal.'}</p>
        {info.action === 'stop_then_up' && <p>{zh
          ? '安排维护窗口执行 usdb-node down，服务会短时中断。确认包括 Bitcoin 在内的全部节点容器已停止。'
          : 'Schedule downtime for usdb-node down. Confirm all node containers including Bitcoin have stopped.'}</p>}
        <p>{zh ? '运行 usdb-node up，再用 usdb-node status --watch 核对同步进度。' : 'Run usdb-node up and verify progress with usdb-node status --watch.'}</p>
      </> : <p>{zh ? '暂缓停机，运行 usdb-node status --details 核对原因。' : 'Defer shutdown. Review usdb-node status --details.'}</p>}
    </section>
  )
}
