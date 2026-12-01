/**
 * 本机壳（桌面 EXE / 安卓 WebView）的会话续期 —— **只在外壳里启用**。
 *
 * ## 为什么要有这个文件
 *
 * 壳的免登链路是：外壳签一枚 `local_shell` 令牌 → `POST /api/login/session`
 * 换 HttpOnly Cookie → 令牌丢弃。会话真正的寿命全看那枚 Cookie。
 *
 * 2026-12-01 之前它跟着 `ADMIN_JWT_EXPIRE_HOURS`（默认 4 小时）走，于是
 * **超过 4 小时控制台就死一次**：Cookie 被 WebView / 浏览器丢掉 → 心跳第一拍
 * 401 → `redirectToLogin` 整页跳 `/admin`。壳侧为此加过「每 3.5 小时偷偷重载
 * 一次」的保温 —— 用户在页面里做题做到一半被刷新，体验更差。
 *
 * 根治有两层：
 *
 * 1. **服务端**（`admin/server.py:_session_cookie_max_age`）：本机壳的 Cookie
 *    按 `ADMIN_LOCAL_SHELL_COOKIE_DAYS`（默认 30 天）下发，不再跟 4 小时绑定；
 * 2. **前端**（本文件）：定期用当前 Cookie 续一次（`GET /api/login/session`），
 *    即便系统清理了 Cookie、或跨过 30 天，页面也不用整页重载。
 *
 * ## 为什么只在壳里跑
 *
 * 普通浏览器登录（密码 / 分享链接）故意只要 4 小时：凭证泄露时暴露窗口就是
 * 这个数。挂一个自动续期等于把「4 小时」变成永久会话 —— 那是安全回退，不做。
 * 壳的前提是「进程跑在这台机器上」，续期不扩大任何攻击面。
 */
import { renewSession } from '@/api/session'
import { isDesktop } from './desktop'

/** 续期间隔：6 小时，比任何一档服务端寿命都短。 */
export const RENEW_INTERVAL_MS = 6 * 60 * 60 * 1000

/** 距上次续期不足这个数就不再发请求（切标签页会频繁触发 visible）。 */
const MIN_GAP_MS = 30 * 60 * 1000

/** 当前是否跑在本机壳里（桌面 pywebview / 安卓 WebView）。 */
export function isNativeShell(): boolean {
  if (typeof window === 'undefined') return false
  if (isDesktop()) return true
  return Boolean((window as unknown as { WBAndroid?: unknown }).WBAndroid)
}

let lastRenewAt = 0
let timer: ReturnType<typeof window.setInterval> | null = null
let onVisible: (() => void) | null = null

/**
 * 续一次。失败不抛给调用方：真失效时 http 层会统一 401 → 回登录 / 换票，
 * 这里只负责「让 Cookie 一直是新的」。
 */
function renewNow(force = false): void {
  if (typeof document === 'undefined') return
  if (document.visibilityState === 'hidden') return
  const now = Date.now()
  if (!force && lastRenewAt && now - lastRenewAt < MIN_GAP_MS) return
  lastRenewAt = now  // 先占位：并发触发（定时器 + 回场）合计只发一次
  void renewSession().catch(() => { lastRenewAt = 0 })
}

/**
 * 启动壳内会话续期，返回停止函数（幂等：重复调用只保留一份）。
 *
 * 只在 `isNativeShell()` 成立时真正做事；浏览器里返回一个空函数，方便在外壳
 * 启动流程里无条件调用。
 */
export function startShellSessionRenewal(intervalMs = RENEW_INTERVAL_MS): () => void {
  const stop = (): void => {
    if (timer !== null) {
      window.clearInterval(timer)
      timer = null
    }
    if (onVisible) {
      document.removeEventListener('visibilitychange', onVisible)
      onVisible = null
    }
  }
  if (!isNativeShell() || typeof document === 'undefined') return stop

  stop()  // 重复启动先收掉上一份，避免定时器叠加
  lastRenewAt = 0
  timer = window.setInterval(() => renewNow(), intervalMs)
  onVisible = (): void => {
    if (document.visibilityState === 'visible') renewNow()
  }
  document.addEventListener('visibilitychange', onVisible)
  return stop
}

/** 仅测试用：复位模块状态。 */
export function resetSessionRenewalForTest(): void {
  if (timer !== null) window.clearInterval(timer)
  timer = null
  if (onVisible) document.removeEventListener('visibilitychange', onVisible)
  onVisible = null
  lastRenewAt = 0
}
