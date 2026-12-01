import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  RENEW_INTERVAL_MS,
  isNativeShell,
  resetSessionRenewalForTest,
  startShellSessionRenewal,
} from './sessionRenewal'

/**
 * 回归测试：本机壳（桌面 / 安卓）的会话续期。
 *
 * 背景见 `sessionRenewal.ts` 顶部：壳的会话寿命以前跟 `ADMIN_JWT_EXPIRE_HOURS`
 * （4 小时）走，于是**超过 4 小时控制台死一次**。服务端已经改成 30 天
 * （`admin/server.py:_session_cookie_max_age`），这一层负责「Cookie 被清掉 /
 * 跨过 30 天」时也能续上，且**只在壳里**跑 —— 浏览器登录故意不续期。
 */
type FetchMock = ReturnType<typeof vi.fn>

function installDesktopBridge(): void {
  ;(window as unknown as { pywebview?: unknown }).pywebview = { api: {} }
}

function installAndroidBridge(): void {
  ;(window as unknown as { WBAndroid?: unknown }).WBAndroid = {}
}

function clearBridges(): void {
  delete (window as unknown as { pywebview?: unknown }).pywebview
  delete (window as unknown as { WBAndroid?: unknown }).WBAndroid
}

describe('壳内会话续期', () => {
  let fetchMock: FetchMock

  beforeEach(() => {
    resetSessionRenewalForTest()
    clearBridges()
    vi.useFakeTimers()
    fetchMock = vi.fn(async () =>
      new Response('{"ok":true}', {
        status: 200,
        headers: { 'content-type': 'application/json' },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => {
    resetSessionRenewalForTest()
    clearBridges()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('浏览器里不是原生壳', () => {
    expect(isNativeShell()).toBe(false)
  })

  it('桌面壳 / 安卓壳都能识别', () => {
    installDesktopBridge()
    expect(isNativeShell()).toBe(true)
    clearBridges()
    installAndroidBridge()
    expect(isNativeShell()).toBe(true)
  })

  it('浏览器里不挂定时器、不发请求', async () => {
    const stop = startShellSessionRenewal(1000)
    await vi.advanceTimersByTimeAsync(5000)
    expect(fetchMock).not.toHaveBeenCalled()
    stop()
  })

  it('桌面壳里到点续一次会话', async () => {
    installDesktopBridge()
    const stop = startShellSessionRenewal(1000)
    await vi.advanceTimersByTimeAsync(1000)
    expect(fetchMock).toHaveBeenCalled()
    const urls = fetchMock.mock.calls.map((call) => String(call[0]))
    expect(urls.some((url) => url.includes('/api/login/session'))).toBe(true)
    stop()
  })

  it('安卓壳里同样续期（APK 的 WebView Cookie 也会被清）', async () => {
    installAndroidBridge()
    const stop = startShellSessionRenewal(1000)
    await vi.advanceTimersByTimeAsync(1000)
    expect(fetchMock).toHaveBeenCalled()
    stop()
  })

  it('stop() 之后不再请求', async () => {
    installDesktopBridge()
    const stop = startShellSessionRenewal(1000)
    await vi.advanceTimersByTimeAsync(1000)
    fetchMock.mockClear()
    stop()
    await vi.advanceTimersByTimeAsync(10_000)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('默认间隔是 6 小时，短于服务端 30 天的壳 Cookie', () => {
    expect(RENEW_INTERVAL_MS).toBe(6 * 60 * 60 * 1000)
    expect(RENEW_INTERVAL_MS).toBeLessThan(30 * 24 * 60 * 60 * 1000)
  })
})
