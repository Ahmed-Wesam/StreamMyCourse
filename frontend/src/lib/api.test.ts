/**
 * @vitest-environment jsdom
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const fetchAuthSessionMock = vi.hoisted(() => vi.fn())

vi.mock('aws-amplify/auth', () => ({
  fetchAuthSession: (...args: unknown[]) => fetchAuthSessionMock(...args),
}))

vi.mock('./auth', () => ({
  isAuthConfigured: () => true,
}))

const notifySessionSupersededMock = vi.hoisted(() => vi.fn())
vi.mock('./student-session-notify', () => ({
  notifySessionSuperseded: (...args: unknown[]) => notifySessionSupersededMock(...args),
}))

vi.mock('./student-session-refresh', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./student-session-refresh')>()
  return {
    ...actual,
    registerStudentSessionRefreshMetadata: vi.fn(),
  }
})

import {
  ApiError,
  checkoutComplete,
  createCheckoutSession,
  getCheckoutStatus,
  getBundle,
  getPurchases,
  createCourse,
  createCourseModule,
  createLesson,
  deleteCourse,
  deleteCourseModule,
  deleteLesson,
  enrollInCourse,
  fetchMe,
  getCourse,
  getCourseProgress,
  getPlaybackUrl,
  getUploadUrl,
  isAlreadyCanceledError,
  isAlreadySubscribedError,
  isBillingUnconfiguredError,
  isCannotCancelError,
  isProviderAgreementMissingError,
  isProviderCancelFailedError,
  isCheckoutInProgressError,
  isCourseAccessDeniedError,
  isEnrollmentRequiredError,
  isLastModuleDeleteError,
  isMediaCleanupUnavailableError,
  isNotSubscribedError,
  isPlaybackAuthRequiredError,
  isWatermarkProfileIncompleteError,
  isProgressRdsUnavailableError,
  isSessionSupersededError,
  isSubscriptionRequiredError,
  listCourseModules,
  listCourses,
  listInstructorCourses,
  listLessons,
  markCourseThumbnailReady,
  markLessonVideoReady,
  publishCourse,
  updateCourse,
  updateLessonProgress,
} from './api'

describe('catalog GET without signed-in session', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        if (url.includes('/modules') && init?.method === 'POST') {
          return new Response(JSON.stringify({ moduleId: 'm1', order: 0 }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        }
        if (url.includes('/modules') && init?.method === 'DELETE') {
          return new Response(JSON.stringify({ moduleId: 'm1', deleted: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        }
        const body = url.includes('/lessons')
          ? []
          : url.includes('/modules')
            ? [{ id: 'm1', title: 'Intro', description: '', order: 0 }]
            : { id: 'x', title: 'T', description: 'D', status: 'PUBLISHED' }
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
    fetchAuthSessionMock.mockResolvedValue({ tokens: {} })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('getCourse does not send Authorization when no id token', async () => {
    await getCourse('course-1')
    expect(fetch).toHaveBeenCalledTimes(1)
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const h = new Headers(init?.headers as HeadersInit)
    expect(h.has('Authorization')).toBe(false)
  })

  it('listLessons does not send Authorization when no id token', async () => {
    await listLessons('course-1')
    expect(fetch).toHaveBeenCalledTimes(1)
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const h = new Headers(init?.headers as HeadersInit)
    expect(h.has('Authorization')).toBe(false)
  })

  it('getCourse sends Bearer when id token is present', async () => {
    fetchAuthSessionMock.mockResolvedValue({
      tokens: { idToken: 'jwt-token-abc' },
    })
    await getCourse('course-1')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const h = new Headers(init?.headers as HeadersInit)
    expect(h.get('Authorization')).toBe('Bearer jwt-token-abc')
  })

  it('listLessons sends Bearer when id token is present', async () => {
    fetchAuthSessionMock.mockResolvedValue({
      tokens: { idToken: 'jwt-token-xyz' },
    })
    await listLessons('course-1')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const h = new Headers(init?.headers as HeadersInit)
    expect(h.get('Authorization')).toBe('Bearer jwt-token-xyz')
  })

  it('listCourseModules sends Bearer when id token is present', async () => {
    fetchAuthSessionMock.mockResolvedValue({
      tokens: { idToken: 'jwt-token-modules' },
    })
    await listCourseModules('course-1')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const h = new Headers(init?.headers as HeadersInit)
    expect(h.get('Authorization')).toBe('Bearer jwt-token-modules')
  })

  it('listCourseModules calls /courses/{id}/modules', async () => {
    await listCourseModules('course-1')
    expect(fetch).toHaveBeenCalledTimes(1)
    const [url] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/course-1/modules')
  })

  it('createCourseModule posts to /courses/{id}/modules with title only when description omitted', async () => {
    await createCourseModule('course-1', { title: 'Intro' })
    expect(fetch).toHaveBeenCalledTimes(1)
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/course-1/modules')
    expect(init?.method).toBe('POST')
    const sent = JSON.parse((init?.body as string) ?? '{}') as Record<string, unknown>
    expect(sent).toEqual({ title: 'Intro' })
  })

  it('createCourseModule includes description when provided', async () => {
    await createCourseModule('course-1', { title: 'Intro', description: 'desc' })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const sent = JSON.parse((init?.body as string) ?? '{}') as Record<string, unknown>
    expect(sent).toEqual({ title: 'Intro', description: 'desc' })
  })

  it('deleteCourseModule deletes /courses/{id}/modules/{moduleId}', async () => {
    await deleteCourseModule('course-1', 'm1')
    expect(fetch).toHaveBeenCalledTimes(1)
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/course-1/modules/m1')
    expect(init?.method).toBe('DELETE')
  })
})

describe('isSessionSupersededError', () => {
  it('matches session_superseded code', () => {
    expect(isSessionSupersededError(new ApiError('signed in elsewhere', 401, 'session_superseded'))).toBe(true)
  })

  it('is false for other 401 codes', () => {
    expect(isSessionSupersededError(new ApiError('auth', 401, 'unauthorized'))).toBe(false)
  })

  it('is false for non-ApiError', () => {
    expect(isSessionSupersededError(new Error('session_superseded'))).toBe(false)
  })
})

describe('isEnrollmentRequiredError', () => {
  it('matches enrollment_required code', () => {
    expect(isEnrollmentRequiredError(new ApiError('x', 403, 'enrollment_required'))).toBe(true)
  })

  it('matches 403 with enrollment wording when code omitted', () => {
    expect(isEnrollmentRequiredError(new ApiError('Enrollment required to view', 403))).toBe(true)
    expect(isEnrollmentRequiredError(new ApiError('Forbidden', 403))).toBe(false)
  })

  it('is false for non-ApiError', () => {
    expect(isEnrollmentRequiredError(new Error('enrollment'))).toBe(false)
  })
})

describe('isSubscriptionRequiredError', () => {
  it('matches purchase_required and legacy subscription_required codes', () => {
    expect(isSubscriptionRequiredError(new ApiError('x', 403, 'purchase_required'))).toBe(true)
    expect(isSubscriptionRequiredError(new ApiError('x', 403, 'subscription_required'))).toBe(true)
  })

  it('is false for enrollment_required', () => {
    expect(isSubscriptionRequiredError(new ApiError('x', 403, 'enrollment_required'))).toBe(false)
  })
})

describe('isCourseAccessDeniedError', () => {
  it('matches subscription or enrollment codes', () => {
    expect(isCourseAccessDeniedError(new ApiError('x', 403, 'purchase_required'))).toBe(true)
    expect(isCourseAccessDeniedError(new ApiError('x', 403, 'subscription_required'))).toBe(true)
    expect(isCourseAccessDeniedError(new ApiError('x', 403, 'enrollment_required'))).toBe(true)
    expect(isCourseAccessDeniedError(new ApiError('Forbidden', 403))).toBe(false)
  })
})

describe('isWatermarkProfileIncompleteError', () => {
  it('is true for 403 watermark_profile_incomplete', () => {
    expect(
      isWatermarkProfileIncompleteError(
        new ApiError('profile is missing', 403, 'watermark_profile_incomplete'),
      ),
    ).toBe(true)
    expect(isWatermarkProfileIncompleteError(new ApiError('Forbidden', 403))).toBe(false)
  })
})

describe('isPlaybackAuthRequiredError', () => {
  it('is true for 401 ApiError', () => {
    expect(isPlaybackAuthRequiredError(new ApiError('nope', 403))).toBe(false)
    expect(isPlaybackAuthRequiredError(new ApiError('auth', 401, 'unauthorized'))).toBe(true)
  })

  it('is true when code is unauthorized even if status is not 401', () => {
    expect(isPlaybackAuthRequiredError(new ApiError('auth', 403, 'unauthorized'))).toBe(true)
  })

  it('is false for non-ApiError', () => {
    expect(isPlaybackAuthRequiredError(new Error('fail'))).toBe(false)
  })

  it('is false for session_superseded (handled by StudentSessionGuard)', () => {
    expect(
      isPlaybackAuthRequiredError(new ApiError('signed in elsewhere', 401, 'session_superseded')),
    ).toBe(false)
  })
})

describe('module error helpers', () => {
  it('isLastModuleDeleteError matches 400 + last_module_required code before message', () => {
    expect(isLastModuleDeleteError(new ApiError('Anything', 400, 'last_module_required'))).toBe(true)
    expect(isLastModuleDeleteError(new ApiError('Cannot delete the last module in a course', 400))).toBe(true)
    expect(isLastModuleDeleteError(new ApiError('Cannot delete module', 400))).toBe(false)
    expect(isLastModuleDeleteError(new ApiError('Cannot delete the last module in a course', 500))).toBe(false)
    expect(isLastModuleDeleteError(new Error('Cannot delete the last module in a course'))).toBe(false)
  })

  it('isMediaCleanupUnavailableError matches 503 + media_cleanup_unavailable code before message', () => {
    expect(isMediaCleanupUnavailableError(new ApiError('Anything', 503, 'media_cleanup_unavailable'))).toBe(true)
    expect(isMediaCleanupUnavailableError(new ApiError('Media cleanup queue is not configured', 503))).toBe(true)
    expect(isMediaCleanupUnavailableError(new ApiError('progress requires rds', 503, 'progress_requires_rds'))).toBe(
      false,
    )
    expect(isMediaCleanupUnavailableError(new ApiError('Progress requires RDS', 503, 'progress_requires_rds'))).toBe(
      false,
    )
    expect(isMediaCleanupUnavailableError(new ApiError('Media cleanup queue is not configured', 500))).toBe(false)
    expect(isMediaCleanupUnavailableError(new Error('Media cleanup queue is not configured'))).toBe(false)
  })
})

describe('getCourseProgress', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(
          JSON.stringify({
            courseId: 'course-1',
            totalReadyLessons: 3,
            completedCount: 1,
            percentComplete: 33,
            lessons: [
              { lessonId: 'l1', completed: true, lastPositionSec: 120, completedAt: '2024-01-01T00:00:00Z' },
              { lessonId: 'l2', completed: false, lastPositionSec: 30 },
              { lessonId: 'l3', completed: false, lastPositionSec: 0 },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }),
    )
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('calls correct endpoint /courses/{id}/progress', async () => {
    await getCourseProgress('course-1')
    expect(fetch).toHaveBeenCalledTimes(1)
    const [url] = vi.mocked(fetch).mock.calls[0]
    expect(url).toContain('/courses/course-1/progress')
  })
})

describe('updateLessonProgress', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(
          JSON.stringify({ ok: true, lessonProgress: { lessonId: 'l1', completed: true, lastPositionSec: 100 } }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }),
    )
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('calls correct endpoint with PUT and maps body to position/duration', async () => {
    await updateLessonProgress('course-1', 'lesson-1', {
      lastPositionSec: 100,
      durationSec: 600,
      markComplete: true,
    })
    expect(fetch).toHaveBeenCalledTimes(1)
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(url).toContain('/courses/course-1/lessons/lesson-1/progress')
    expect(init?.method).toBe('PUT')
    const sent = JSON.parse((init?.body as string) ?? '{}') as Record<string, unknown>
    expect(sent).toEqual({ position: 100, duration: 600, markComplete: true })
  })

  it('includes markIncomplete when requested', async () => {
    await updateLessonProgress('course-1', 'lesson-1', {
      lastPositionSec: 0,
      durationSec: 120,
      markIncomplete: true,
    })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const sent = JSON.parse((init?.body as string) ?? '{}') as Record<string, unknown>
    expect(sent).toEqual({ position: 0, duration: 120, markIncomplete: true })
  })
})

describe('isProgressRdsUnavailableError', () => {
  it('returns true for 503 with code progress_requires_rds', () => {
    expect(isProgressRdsUnavailableError(new ApiError('RDS unavailable', 503, 'progress_requires_rds'))).toBe(true)
  })

  it('returns false for other codes', () => {
    expect(isProgressRdsUnavailableError(new ApiError('Other error', 503, 'other_code'))).toBe(false)
    expect(isProgressRdsUnavailableError(new ApiError('No code', 503))).toBe(false)
  })

  it('returns false for non-503 errors even with correct code', () => {
    expect(isProgressRdsUnavailableError(new ApiError('Not 503', 500, 'progress_requires_rds'))).toBe(false)
  })

  it('returns false for non-ApiError', () => {
    expect(isProgressRdsUnavailableError(new Error('fail'))).toBe(false)
  })
})

describe('checkout session error helpers', () => {
  it('isBillingUnconfiguredError matches 503 billing_unconfigured', () => {
    expect(isBillingUnconfiguredError(new ApiError('x', 503, 'billing_unconfigured'))).toBe(true)
    expect(isBillingUnconfiguredError(new ApiError('x', 503, 'other'))).toBe(false)
    expect(isBillingUnconfiguredError(new ApiError('x', 500, 'billing_unconfigured'))).toBe(false)
  })

  it('isAlreadySubscribedError matches 409 already_subscribed', () => {
    expect(isAlreadySubscribedError(new ApiError('x', 409, 'already_subscribed'))).toBe(true)
    expect(isAlreadySubscribedError(new ApiError('x', 409, 'checkout_in_progress'))).toBe(false)
  })

  it('isCheckoutInProgressError matches 409 checkout_in_progress', () => {
    expect(isCheckoutInProgressError(new ApiError('x', 409, 'checkout_in_progress'))).toBe(true)
    expect(isCheckoutInProgressError(new ApiError('x', 409, 'already_subscribed'))).toBe(false)
  })
})

describe('subscription manage error helpers', () => {
  it('isNotSubscribedError matches 404 not_subscribed', () => {
    expect(isNotSubscribedError(new ApiError('x', 404, 'not_subscribed'))).toBe(true)
    expect(isNotSubscribedError(new ApiError('x', 404, 'not_found'))).toBe(false)
  })

  it('isAlreadyCanceledError matches 409 already_canceled', () => {
    expect(isAlreadyCanceledError(new ApiError('x', 409, 'already_canceled'))).toBe(true)
    expect(isAlreadyCanceledError(new ApiError('x', 409, 'cannot_cancel'))).toBe(false)
  })

  it('isCannotCancelError matches 409 cannot_cancel', () => {
    expect(isCannotCancelError(new ApiError('x', 409, 'cannot_cancel'))).toBe(true)
    expect(isCannotCancelError(new ApiError('x', 409, 'already_canceled'))).toBe(false)
  })

  it('isProviderCancelFailedError matches 502 provider_cancel_failed', () => {
    expect(isProviderCancelFailedError(new ApiError('x', 502, 'provider_cancel_failed'))).toBe(true)
    expect(isProviderCancelFailedError(new ApiError('x', 503, 'provider_cancel_failed'))).toBe(false)
  })

  it('isProviderAgreementMissingError matches 502 provider_agreement_missing', () => {
    expect(isProviderAgreementMissingError(new ApiError('x', 502, 'provider_agreement_missing'))).toBe(true)
    expect(isProviderAgreementMissingError(new ApiError('x', 502, 'provider_cancel_failed'))).toBe(false)
  })
})

describe('getBundle', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(JSON.stringify({ amountMinor: 150_000, currency: 'JOD' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: undefined })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('GETs /billing/bundle', async () => {
    const result = await getBundle()
    expect(result).toEqual({ amountMinor: 150_000, currency: 'JOD' })
    const [url] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/billing/bundle')
  })
})

describe('getPurchases', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(
          JSON.stringify({
            purchases: [
              {
                id: 'p1',
                productType: 'course',
                courseId: 'c1',
                status: 'paid',
                amountMinor: 50_000,
                currency: 'JOD',
                createdAt: '2026-03-01T00:00:00.000Z',
              },
            ],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('GETs /billing/purchases with Bearer token', async () => {
    const rows = await getPurchases()
    expect(rows).toHaveLength(1)
    expect(rows[0]?.productType).toBe('course')
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/billing/purchases')
    const h = new Headers(init?.headers as HeadersInit)
    expect(h.get('Authorization')).toBe('Bearer t')
  })
})

describe('createCheckoutSession', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(
          JSON.stringify({
            checkoutId: 'CHK-1',
            integrity: 'sha384-test',
            sdkUrl: 'https://sdk.example.test/unified-checkout.js',
            shopperResultUrl: 'https://student.example/billing/result',
          }),
          {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          },
        )
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('POSTs bundle checkout body', async () => {
    const result = await createCheckoutSession({ productType: 'bundle' })
    expect(result.checkoutId).toBe('CHK-1')
    expect(result.sdkUrl).toBe('https://sdk.example.test/unified-checkout.js')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({ productType: 'bundle' })
  })

  it('POSTs course checkout with courseId', async () => {
    await createCheckoutSession({ productType: 'course', courseId: 'c1' })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({
      productType: 'course',
      courseId: 'c1',
    })
  })

  it('throws ApiError with already_owned from failed responses', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(JSON.stringify({ message: 'Already owned', code: 'already_owned' }), {
          status: 409,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    await expect(createCheckoutSession({ productType: 'bundle' })).rejects.toMatchObject({
      status: 409,
      code: 'already_owned',
    })
  })
})

describe('getCheckoutStatus', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(JSON.stringify({ status: 'pending' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('POSTs /billing/checkout-status with purchaseId only', async () => {
    const result = await getCheckoutStatus('purch-abc')
    expect(result.status).toBe('pending')
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/billing/checkout-status')
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({ purchaseId: 'purch-abc' })
  })
})

describe('checkoutComplete', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(JSON.stringify({ status: 'paid' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('POSTs /billing/checkout-complete with purchaseId and resultJwt', async () => {
    const result = await checkoutComplete('purch-abc', 'result-jwt-1')
    expect(result.status).toBe('paid')
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/billing/checkout-complete')
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({
      purchaseId: 'purch-abc',
      resultJwt: 'result-jwt-1',
    })
  })

  it('throws ApiError with invalid_result_token from failed responses', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(JSON.stringify({ message: 'Invalid result token', code: 'invalid_result_token' }), {
          status: 400,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    await expect(checkoutComplete('purch-abc', 'bad')).rejects.toMatchObject({
      status: 400,
      code: 'invalid_result_token',
    })
  })
})

describe('setBundlePrice', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(
          JSON.stringify({ amountMinor: 150_000, currency: 'JOD' }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('PATCHes /billing/bundle with amountMinor', async () => {
    const { setBundlePrice } = await import('./api/pricing')
    const offer = await setBundlePrice(150_000)
    expect(offer.amountMinor).toBe(150_000)
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/billing/bundle')
    expect(init?.method).toBe('PATCH')
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({ amountMinor: 150_000 })
  })
})

describe('enrollInCourse', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(JSON.stringify({ courseId: 'c1', enrolled: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('POSTs to /courses/{id}/enroll', async () => {
    await enrollInCourse('course-99')
    expect(fetch).toHaveBeenCalledTimes(1)
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/course-99/enroll')
    expect(init?.method).toBe('POST')
  })
})

describe('getUploadUrl', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_input, init) => {
        const body = JSON.parse((init?.body as string) ?? '{}') as Record<string, string>
        return new Response(
          JSON.stringify({
            uploadUrl: 'https://s3.example/put',
            videoKey: body.lessonId ? 'vk' : undefined,
            thumbnailKey: body.uploadKind === 'lessonThumbnail' ? 'tk' : undefined,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        )
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('posts lesson video shape with lessonId', async () => {
    await getUploadUrl('a.mp4', 'video/mp4', { courseId: 'c1', lessonId: 'l1' })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const body = JSON.parse((init?.body as string) ?? '{}') as Record<string, string>
    expect(body).toMatchObject({
      filename: 'a.mp4',
      contentType: 'video/mp4',
      courseId: 'c1',
      lessonId: 'l1',
    })
    expect(body.uploadKind).toBeUndefined()
  })

  it('posts course thumbnail shape', async () => {
    await getUploadUrl('t.jpg', 'image/jpeg', { courseId: 'c1', uploadKind: 'thumbnail' })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const body = JSON.parse((init?.body as string) ?? '{}') as Record<string, string>
    expect(body.uploadKind).toBe('thumbnail')
    expect(body.lessonId).toBeUndefined()
  })

  it('posts lesson thumbnail shape', async () => {
    await getUploadUrl('thumb.jpg', 'image/jpeg', {
      courseId: 'c1',
      lessonId: 'l2',
      uploadKind: 'lessonThumbnail',
    })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    const body = JSON.parse((init?.body as string) ?? '{}') as Record<string, string>
    expect(body.uploadKind).toBe('lessonThumbnail')
    expect(body.lessonId).toBe('l2')
  })
})

describe('markLessonVideoReady', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        return new Response(JSON.stringify({ lessonId: 'l1', videoStatus: 'ready' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('PUTs without JSON body when no thumbnailKey', async () => {
    await markLessonVideoReady('c1', 'l1')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(init?.method)).toBe('PUT')
    expect(init?.body).toBeUndefined()
  })

  it('PUTs thumbnailKey in body when provided', async () => {
    await markLessonVideoReady('c1', 'l1', { thumbnailKey: 'k-thumb' })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({ thumbnailKey: 'k-thumb' })
  })

  it('omits body when thumbnailKey is empty string', async () => {
    await markLessonVideoReady('c1', 'l1', { thumbnailKey: '' })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(init?.body).toBeUndefined()
  })
})

describe('failedResponseError via non-JSON body', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('not json', { status: 502, statusText: 'Bad Gateway' })),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: {} })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })

  it('getCourse throws ApiError with status text when body is not JSON', async () => {
    await expect(getCourse('x')).rejects.toMatchObject({
      name: 'ApiError',
      status: 502,
      message: 'Request failed: 502',
    })
  })
})

describe('listCourses', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify([{ id: 'c1', title: 'A', description: '', status: 'PUBLISHED' }]), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: {} })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('GETs /courses', async () => {
    const rows = await listCourses()
    expect(rows).toHaveLength(1)
    const [url] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toMatch(/\/courses$/)
  })
})

describe('listInstructorCourses', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify([{ id: 'm1', title: 'Draft', description: '', status: 'DRAFT' }]), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('GETs /courses/mine', async () => {
    await listInstructorCourses()
    const [url] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/mine')
  })
})

describe('createCourse updateCourse deleteCourse publishCourse', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_input, init) => {
        const method = init?.method ?? 'GET'
        const body = init?.body ? JSON.parse(init.body as string) : {}
        if (method === 'POST')
          return new Response(JSON.stringify({ id: 'new', status: 'DRAFT' }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        if (method === 'PUT' && String(_input).includes('/publish'))
          return new Response(JSON.stringify({ id: 'c1', status: 'PUBLISHED' }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        if (method === 'PUT')
          return new Response(JSON.stringify({ id: body.title ? 'c1' : 'c1', updated: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        if (method === 'DELETE')
          return new Response(JSON.stringify({ id: 'c1', deleted: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        return new Response('{}', { status: 200 })
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('createCourse POSTs /courses with body', async () => {
    await createCourse({ title: 'T', description: 'D' })
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toMatch(/\/courses$/)
    expect(init?.method).toBe('POST')
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({ title: 'T', description: 'D' })
  })
  it('updateCourse PUTs /courses/{id}', async () => {
    await updateCourse('c9', { title: 'T2', description: 'D2' })
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/c9')
    expect(init?.method).toBe('PUT')
  })
  it('deleteCourse DELETEs /courses/{id}', async () => {
    await deleteCourse('c9')
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/c9')
    expect(init?.method).toBe('DELETE')
  })
  it('publishCourse PUTs /courses/{id}/publish', async () => {
    await publishCourse('c9')
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/c9/publish')
    expect(init?.method).toBe('PUT')
  })
})

describe('getPlaybackUrl fetchMe deleteLesson markCourseThumbnailReady', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input, init) => {
        const url = String(input)
        const method = init?.method ?? 'GET'
        if (url.includes('/playback/'))
          return new Response(
            JSON.stringify({
              provider: 's3',
              playbackUrl: 'https://cdn.example/video.m3u8',
            }),
            {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        if (url.includes('/users/me'))
          return new Response(
            JSON.stringify({
              userId: 'u1',
              email: 'e@e.com',
              role: 'student',
              cognitoSub: 's',
              createdAt: '',
              updatedAt: '',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          )
        if (method === 'DELETE' && url.includes('/lessons/'))
          return new Response(JSON.stringify({ lessonId: 'l1', deleted: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        if (method === 'PUT' && url.includes('/thumbnail-ready'))
          return new Response(JSON.stringify({ id: 'c1', thumbnailReady: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        return new Response('{}', { status: 200 })
      }),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('getPlaybackUrl GETs /playback/{courseId}/{lessonId}', async () => {
    const p = await getPlaybackUrl('c1', 'l1')
    expect(p.provider).toBe('s3')
    if (p.provider === 's3') {
      expect(p.playbackUrl).toContain('m3u8')
    }
    const [url] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/playback/c1/l1')
  })
  it('getPlaybackUrl returns kinescope payload shape when provider response is returned', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input, init) => {
        const url = String(input)
        const method = init?.method ?? 'GET'
        if (url.includes('/playback/') && method === 'GET') {
          return new Response(
            JSON.stringify({
              provider: 'kinescope',
              videoId: 'ks-video-1',
              drmAuthToken: 'drm-token-1',
              watermarkText: 'Jane Doe\njane@gmail.com',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          )
        }
        if (url.includes('/users/me'))
          return new Response(
            JSON.stringify({
              userId: 'u1',
              email: 'e@e.com',
              role: 'student',
              cognitoSub: 's',
              createdAt: '',
              updatedAt: '',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          )
        if (method === 'DELETE' && url.includes('/lessons/'))
          return new Response(JSON.stringify({ lessonId: 'l1', deleted: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        if (method === 'PUT' && url.includes('/thumbnail-ready'))
          return new Response(JSON.stringify({ id: 'c1', thumbnailReady: true }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          })
        return new Response('{}', { status: 200 })
      }),
    )

    const p = await getPlaybackUrl('c1', 'l1')
    expect('provider' in p && p.provider === 'kinescope').toBe(true)
    if ('provider' in p && p.provider === 'kinescope') {
      expect(p.videoId).toBe('ks-video-1')
      expect(p.drmAuthToken).toBe('drm-token-1')
      expect(p.watermarkText).toBe('Jane Doe\njane@gmail.com')
    }
  })
  it('fetchMe GETs /users/me', async () => {
    const me = await fetchMe()
    expect(me.email).toBe('e@e.com')
    const [url] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/users/me')
  })
  it('deleteLesson DELETEs lesson path', async () => {
    await deleteLesson('c1', 'l9')
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/c1/lessons/l9')
    expect(init?.method).toBe('DELETE')
  })
  it('markCourseThumbnailReady PUTs thumbnailKey', async () => {
    await markCourseThumbnailReady('c1', 'key-abc')
    const [url, init] = vi.mocked(fetch).mock.calls[0]
    expect(String(url)).toContain('/courses/c1/thumbnail-ready')
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({ thumbnailKey: 'key-abc' })
  })
})

describe('createLesson', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ lessonId: 'l1', moduleId: 'm1', order: 0 }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('POSTs lesson with optional moduleId', async () => {
    await createLesson('c1', { title: 'L', moduleId: 'm2' })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(JSON.parse((init?.body as string) ?? '{}')).toEqual({ title: 'L', moduleId: 'm2' })
  })
})

describe('fetchAuthSession forceRefresh when first session has no token', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ id: 'x', title: 'T', description: 'D', status: 'PUBLISHED' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    fetchAuthSessionMock.mockReset()
    fetchAuthSessionMock
      .mockResolvedValueOnce({ tokens: { idToken: undefined } })
      .mockResolvedValueOnce({ tokens: { idToken: 'refreshed-jwt' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('calls fetchAuthSession with forceRefresh only then sends Bearer', async () => {
    await getCourse('c1')
    expect(fetchAuthSessionMock).toHaveBeenCalledTimes(2)
    expect(fetchAuthSessionMock.mock.calls[0][0]).toBeUndefined()
    expect(fetchAuthSessionMock.mock.calls[1][0]).toEqual({ forceRefresh: true })
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(new Headers(init?.headers as HeadersInit).get('Authorization')).toBe('Bearer refreshed-jwt')
  })
})

describe('bearerFromSession edge cases', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    fetchAuthSessionMock.mockReset()
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ id: 'x', title: 'T', description: 'D', status: 'PUBLISHED' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('does not send Authorization when id token string is only whitespace', async () => {
    fetchAuthSessionMock
      .mockResolvedValueOnce({ tokens: { idToken: '  \t  ' } })
      .mockResolvedValueOnce({ tokens: { idToken: '   ' } })
    await getCourse('c1')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(new Headers(init?.headers as HeadersInit).has('Authorization')).toBe(false)
  })
  it('sends Bearer when id token is non-string with usable toString', async () => {
    fetchAuthSessionMock.mockResolvedValue({
      tokens: { idToken: { toString: () => '  embedded  ' } },
    })
    await getCourse('c1')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(new Headers(init?.headers as HeadersInit).get('Authorization')).toBe('Bearer embedded')
  })
  it('does not send Authorization when toString yields object sentinel', async () => {
    fetchAuthSessionMock.mockResolvedValue({
      tokens: { idToken: { toString: () => '[object Object]' } },
    })
    await getCourse('c1')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(new Headers(init?.headers as HeadersInit).has('Authorization')).toBe(false)
  })
})

describe('authHeader swallows fetchAuthSession errors', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ id: 'x', title: 'T', description: 'D', status: 'PUBLISHED' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    fetchAuthSessionMock.mockRejectedValue(new Error('session offline'))
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('issues request without Authorization header', async () => {
    await getCourse('c1')
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(new Headers(init?.headers as HeadersInit).has('Authorization')).toBe(false)
  })
})

describe('authHeader refresh failure', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ id: 'x', title: 'T', description: 'D', status: 'PUBLISHED' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    fetchAuthSessionMock.mockReset()
    fetchAuthSessionMock
      .mockResolvedValueOnce({ tokens: {} })
      .mockRejectedValueOnce(new Error('refresh denied'))
    notifySessionSupersededMock.mockClear()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('does not notify session superseded on generic refresh failure', async () => {
    await getCourse('c1')
    expect(notifySessionSupersededMock).not.toHaveBeenCalled()
    const [, init] = vi.mocked(fetch).mock.calls[0]
    expect(new Headers(init?.headers as HeadersInit).has('Authorization')).toBe(false)
  })

  it('notifies session superseded when refresh fails with Cognito stale-session deny', async () => {
    fetchAuthSessionMock
      .mockReset()
      .mockResolvedValueOnce({ tokens: {} })
      .mockRejectedValueOnce(
        new Error(
          'student refresh session superseded (client_metadata_session_id_vs_rds_active)',
        ),
      )
    await getCourse('c1')
    expect(notifySessionSupersededMock).toHaveBeenCalledTimes(1)
  })
})

describe('failedResponseError parses JSON body', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ message: '  not found  ', code: '  missing  ' }), {
          status: 404,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: {} })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('maps message and code from JSON error payload', async () => {
    await expect(getCourse('missing')).rejects.toMatchObject({
      name: 'ApiError',
      status: 404,
      message: 'not found',
      code: 'missing',
    })
  })
})

describe('getUploadUrl error response', () => {
  const originalEnv = import.meta.env.VITE_API_BASE_URL
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ message: 'quota', code: 'rate_limited' }), {
          status: 429,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    )
    fetchAuthSessionMock.mockResolvedValue({ tokens: { idToken: 't' } })
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = 'https://api.example/v1'
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    ;(import.meta as any).env.VITE_API_BASE_URL = originalEnv
    vi.clearAllMocks()
  })
  it('throws ApiError from upload-url failure', async () => {
    await expect(getUploadUrl('f.png', 'image/png', { courseId: 'c1', uploadKind: 'thumbnail' })).rejects.toMatchObject({
      status: 429,
      message: 'quota',
      code: 'rate_limited',
    })
  })
})
