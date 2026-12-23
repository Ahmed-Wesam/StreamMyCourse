/**
 * @vitest-environment jsdom
 *
 * Handoff (GREEN): expected `data-testid` hooks
 * - `question-bank-studio-loaded` — set when bank + questions list fetches complete
 * - `studio-question-prompt` — prompt input/textarea
 * - `studio-option-key-{n}` / `studio-option-text-{n}` — at least rows 0 and 1 for MCQ options
 * - `studio-add-option` — append another option row if fewer than two are shown initially
 * - `studio-correct-select` — `<select>` whose value is the chosen option key
 * - `studio-add-question-submit` — submit control for createQuestionBankQuestion
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import QuestionBankStudioPage from './QuestionBankStudioPage'

const FORBIDDEN_CLASS_SUBSTRINGS = [
  'emerald-',
  'blue-600',
  'green-',
  'gray-',
  'slate-',
  'amber-',
] as const

function collectClassNames(root: Element): string[] {
  const names: string[] = []
  const walk = (el: Element) => {
    if (typeof el.className === 'string' && el.className.length > 0) {
      names.push(el.className)
    }
    for (const child of el.children) {
      walk(child)
    }
  }
  walk(root)
  return names
}

function findForbiddenPaletteClasses(classNames: string[]): string[] {
  const hits: string[] = []
  for (const cn of classNames) {
    for (const forbidden of FORBIDDEN_CLASS_SUBSTRINGS) {
      if (cn.includes(forbidden)) {
        hits.push(`${forbidden} → ${cn}`)
      }
    }
  }
  return hits
}

function expectRsPaletteOnRoot(root: Element | null) {
  expect(root).toBeTruthy()
  expect(root!.className).toMatch(/text-rs-ink/)
  const violations = findForbiddenPaletteClasses(collectClassNames(root!))
  expect(violations).toEqual([])
}

const api = vi.hoisted(() => ({
  listCourseQuestionBanks: vi.fn(),
  listQuestionBankQuestions: vi.fn(),
  createQuestionBankQuestion: vi.fn(),
  updateQuestionBankQuestion: vi.fn(),
  updateQuestionBankName: vi.fn(),
  deleteQuestionBankQuestion: vi.fn(),
  publishQuestionBank: vi.fn(),
  listCourseModuleQuizzes: vi.fn(),
  listCourseModules: vi.fn(),
}))

const mockNavigate = vi.fn()
const mockRouteParams = vi.hoisted(() => ({ courseId: 'c1', bankId: 'qb1' }))

vi.mock('react-router-dom', async (importOriginal) => {
  const mod = (await importOriginal()) as typeof import('react-router-dom')
  return {
    ...mod,
    useNavigate: () => mockNavigate,
    useParams: () => mockRouteParams,
  }
})

vi.mock('../lib/api/catalog', async (importOriginal) => {
  const mod = (await importOriginal()) as typeof import('../lib/api/catalog')
  return {
    ...mod,
    listCourseModules: (...args: unknown[]) =>
      api.listCourseModules(...args) as ReturnType<typeof mod.listCourseModules>,
  }
})

vi.mock('../lib/api/questionBanks', async (importOriginal) => {
  const mod = (await importOriginal()) as typeof import('../lib/api/questionBanks')
  return {
    ...mod,
    listCourseQuestionBanks: (...args: unknown[]) =>
      api.listCourseQuestionBanks(...args) as ReturnType<typeof mod.listCourseQuestionBanks>,
    listQuestionBankQuestions: (...args: unknown[]) =>
      api.listQuestionBankQuestions(...args) as ReturnType<typeof mod.listQuestionBankQuestions>,
    createQuestionBankQuestion: (...args: unknown[]) =>
      api.createQuestionBankQuestion(...args) as ReturnType<typeof mod.createQuestionBankQuestion>,
    updateQuestionBankQuestion: (...args: unknown[]) =>
      api.updateQuestionBankQuestion(...args) as ReturnType<typeof mod.updateQuestionBankQuestion>,
    updateQuestionBankName: (...args: unknown[]) =>
      api.updateQuestionBankName(...args) as ReturnType<typeof mod.updateQuestionBankName>,
    deleteQuestionBankQuestion: (...args: unknown[]) =>
      api.deleteQuestionBankQuestion(...args) as ReturnType<typeof mod.deleteQuestionBankQuestion>,
    publishQuestionBank: (...args: unknown[]) =>
      api.publishQuestionBank(...args) as ReturnType<typeof mod.publishQuestionBank>,
    listCourseModuleQuizzes: (...args: unknown[]) =>
      api.listCourseModuleQuizzes(...args) as ReturnType<typeof mod.listCourseModuleQuizzes>,
  }
})

function studioTree(initialEntries: string[]) {
  return (
    <MemoryRouter initialEntries={initialEntries}>
      <Routes>
        <Route
          path="/courses/:courseId/question-banks/:bankId"
          element={<QuestionBankStudioPage />}
        />
      </Routes>
    </MemoryRouter>
  )
}

function renderStudio(initialEntries: string[] = ['/courses/c1/question-banks/qb1']) {
  return render(studioTree(initialEntries))
}

describe('QuestionBankStudioPage', () => {
  beforeEach(() => {
    api.listCourseQuestionBanks.mockReset()
    api.listQuestionBankQuestions.mockReset()
    api.createQuestionBankQuestion.mockReset()
    api.updateQuestionBankQuestion.mockReset()
    api.updateQuestionBankName.mockReset()
    api.deleteQuestionBankQuestion.mockReset()
    api.publishQuestionBank.mockReset()
    api.listCourseModuleQuizzes.mockReset()
    api.listCourseModules.mockReset()
    mockNavigate.mockReset()
    mockRouteParams.courseId = 'c1'
    mockRouteParams.bankId = 'qb1'

    api.listCourseQuestionBanks.mockResolvedValue([{ questionBankId: 'qb1', name: 'Chapter 1 quiz', status: 'DRAFT' }])
    api.listQuestionBankQuestions.mockResolvedValue([])
    api.createQuestionBankQuestion.mockResolvedValue({ questionId: 'q-new' })
    api.updateQuestionBankQuestion.mockResolvedValue({ status: 'updated' })
    api.updateQuestionBankName.mockResolvedValue({ questionBankId: 'qb1', name: 'Renamed bank' })
    api.deleteQuestionBankQuestion.mockResolvedValue({ status: 'deleted' })
    api.publishQuestionBank.mockResolvedValue({ status: 'PUBLISHED' })
    api.listCourseModuleQuizzes.mockResolvedValue([])
    api.listCourseModules.mockResolvedValue([])
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('DRAFT bank: submit new MCQ calls createQuestionBankQuestion with prompt, options, correct key', async () => {
    renderStudio()

    await waitFor(() => {
      expect(api.listCourseQuestionBanks).toHaveBeenCalledWith('c1')
      expect(api.listQuestionBankQuestions).toHaveBeenCalledWith('c1', 'qb1')
    })

    await screen.findByTestId('question-bank-studio-loaded')

    const prompt = await screen.findByTestId('studio-question-prompt')
    fireEvent.change(prompt, { target: { value: 'What is 2+2?' } })

    if (!screen.queryByTestId('studio-option-key-1')) {
      fireEvent.click(await screen.findByTestId('studio-add-option'))
    }

    fireEvent.change(await screen.findByTestId('studio-option-key-0'), { target: { value: 'a' } })
    fireEvent.change(await screen.findByTestId('studio-option-text-0'), { target: { value: 'Three' } })
    fireEvent.change(await screen.findByTestId('studio-option-key-1'), { target: { value: 'b' } })
    fireEvent.change(await screen.findByTestId('studio-option-text-1'), { target: { value: 'Four' } })

    const correctSelect = screen.getByTestId('studio-correct-select')
    fireEvent.change(correctSelect, { target: { value: 'b' } })

    fireEvent.click(screen.getByTestId('studio-add-question-submit'))

    await waitFor(() => {
      expect(api.createQuestionBankQuestion).toHaveBeenCalledWith(
        'c1',
        'qb1',
        expect.objectContaining({
          promptText: 'What is 2+2?',
          optionsJson: [
            { key: 'a', text: 'Three' },
            { key: 'b', text: 'Four' },
          ],
          correctOptionKey: 'b',
        }),
      )
    })
  })

  it('DRAFT bank: blocks add when correct answer is not selected', async () => {
    renderStudio()
    await screen.findByTestId('question-bank-studio-loaded')

    fireEvent.change(screen.getByTestId('studio-question-prompt'), { target: { value: 'What is 2+2?' } })
    if (!screen.queryByTestId('studio-option-key-1')) {
      fireEvent.click(screen.getByTestId('studio-add-option'))
    }
    fireEvent.change(screen.getByTestId('studio-option-key-0'), { target: { value: 'a' } })
    fireEvent.change(screen.getByTestId('studio-option-text-0'), { target: { value: 'Three' } })
    fireEvent.change(screen.getByTestId('studio-option-key-1'), { target: { value: 'b' } })
    fireEvent.change(screen.getByTestId('studio-option-text-1'), { target: { value: 'Four' } })

    fireEvent.click(screen.getByTestId('studio-add-question-submit'))

    expect(await screen.findByText('Choose the correct answer.')).toBeTruthy()
    expect(api.createQuestionBankQuestion).not.toHaveBeenCalled()
  })

  it('shows loaded marker after bank and questions list resolve', async () => {
    renderStudio()

    await waitFor(() => {
      expect(api.listQuestionBankQuestions).toHaveBeenCalledWith('c1', 'qb1')
    })

    expect(await screen.findByTestId('question-bank-studio-loaded')).toBeTruthy()
  })

  it('publish panel shows linked module name without a module dropdown', async () => {
    const moduleId = 'eb95796c-1175-4691-9cda-7dca03e9d9c7'
    api.listCourseModuleQuizzes.mockResolvedValue([
      { quizId: 'mq1', moduleId, questionBankId: 'qb1', servedCountN: null },
    ])
    api.listCourseModules.mockResolvedValue([
      { id: moduleId, title: 'Week 2 review', description: '', order: 1 },
    ])

    renderStudio()
    await screen.findByTestId('question-bank-studio-loaded')

    const linkedModule = await screen.findByTestId('studio-linked-module')
    expect(linkedModule.textContent).toContain('Week 2 review')
    expect(linkedModule.textContent).toContain('Attached to module:')
    expect(screen.queryByLabelText(/^Module$/i)).toBeNull()
    expect(screen.queryByText(moduleId)).toBeNull()
  })

  it('linked module panel warns when more than one module quiz is linked', async () => {
    api.listCourseModuleQuizzes.mockResolvedValue([
      { quizId: 'mq1', moduleId: 'm1', questionBankId: 'qb1', servedCountN: null },
      { quizId: 'mq2', moduleId: 'm2', questionBankId: 'qb1', servedCountN: null },
    ])
    api.listCourseModules.mockResolvedValue([
      { id: 'm1', title: 'Module A', description: '', order: 0 },
      { id: 'm2', title: 'Module B', description: '', order: 1 },
    ])

    renderStudio()
    await screen.findByTestId('question-bank-studio-loaded')

    expect(await screen.findByTestId('studio-linked-multiple-modules-warning')).toBeTruthy()
  })

  it('publish panel warns when more than one module quiz is linked', async () => {
    api.listCourseModuleQuizzes.mockResolvedValue([
      { quizId: 'mq1', moduleId: 'm1', questionBankId: 'qb1', servedCountN: null },
      { quizId: 'mq2', moduleId: 'm2', questionBankId: 'qb1', servedCountN: null },
    ])
    api.listCourseModules.mockResolvedValue([
      { id: 'm1', title: 'Module A', description: '', order: 0 },
      { id: 'm2', title: 'Module B', description: '', order: 1 },
    ])

    renderStudio()
    await screen.findByTestId('question-bank-studio-loaded')

    expect(await screen.findByTestId('studio-publish-multiple-modules-warning')).toBeTruthy()
    expect(screen.getAllByText(/more than one module quiz/i).length).toBeGreaterThanOrEqual(1)
  })

  it('shows the bank name in the header and can rename it', async () => {
    renderStudio()

    await screen.findByTestId('question-bank-studio-loaded')

    expect(screen.getByRole('heading', { name: 'Chapter 1 quiz' })).toBeTruthy()
    expect(screen.queryByText('ID: qb1')).toBeNull()

    const nameInput = screen.getByLabelText(/^Question bank name$/i)
    fireEvent.change(nameInput, { target: { value: 'Renamed bank' } })
    // Wait for the controlled input to actually hold the new value before clicking;
    // under parallel load React may not have committed the change when Save fires.
    await waitFor(() => {
      expect((nameInput as HTMLInputElement).value).toBe('Renamed bank')
    })
    fireEvent.click(screen.getByRole('button', { name: /^Save name$/i }))

    await waitFor(() => {
      expect(api.updateQuestionBankName).toHaveBeenCalledWith('c1', 'qb1', { name: 'Renamed bank' })
    })
  })

  it('PUBLISHED bank: published question row has no Edit or Delete controls', async () => {
    api.listCourseQuestionBanks.mockResolvedValue([{ questionBankId: 'qb1', name: 'Published bank', status: 'PUBLISHED' }])
    api.listQuestionBankQuestions.mockResolvedValue([
      {
        questionId: 'pub-q1',
        status: 'PUBLISHED',
        promptText: 'P?',
        optionsJson: [
          { key: 'a', text: 'A' },
          { key: 'b', text: 'B' },
        ],
        correctOptionKey: 'a',
      },
    ])

    renderStudio()

    await screen.findByTestId('question-bank-studio-loaded')

    expect(screen.queryByTestId('studio-question-edit-pub-q1')).toBeNull()
    expect(screen.queryByTestId('studio-question-delete-pub-q1')).toBeNull()

    const publishedBadges = screen.getAllByText('Published')
    expect(publishedBadges.length).toBeGreaterThanOrEqual(1)
  })

  it('DRAFT edit: existing correct key cannot be cleared through the select', async () => {
    api.listQuestionBankQuestions.mockResolvedValue([
      {
        questionId: 'draft-q1',
        status: 'DRAFT',
        promptText: 'Draft?',
        optionsJson: [
          { key: 'a', text: 'A' },
          { key: 'b', text: 'B' },
        ],
        correctOptionKey: 'a',
      },
    ])

    renderStudio()

    await screen.findByTestId('question-bank-studio-loaded')
    fireEvent.click(screen.getByTestId('studio-question-edit-draft-q1'))

    const correctSelect = screen.getByLabelText('Correct answer') as HTMLSelectElement
    const optionValues = Array.from(correctSelect.options).map((option) => option.value)
    expect(optionValues).toEqual(['a', 'b'])
    expect(optionValues).not.toContain('')
  })

  it('PUBLISHED bank: add question form is shown and submit sends correctOptionKey', async () => {
    api.listCourseQuestionBanks.mockResolvedValue([{ questionBankId: 'qb1', name: 'Published bank', status: 'PUBLISHED' }])
    api.listQuestionBankQuestions.mockResolvedValue([])

    renderStudio()

    await screen.findByTestId('question-bank-studio-loaded')

    expect(screen.getByTestId('studio-add-question-submit')).toBeTruthy()

    const prompt = await screen.findByTestId('studio-question-prompt')
    fireEvent.change(prompt, { target: { value: 'New published-bank question' } })

    fireEvent.change(await screen.findByTestId('studio-option-key-0'), { target: { value: 'a' } })
    fireEvent.change(await screen.findByTestId('studio-option-text-0'), { target: { value: 'Alpha' } })
    fireEvent.change(await screen.findByTestId('studio-option-key-1'), { target: { value: 'b' } })
    fireEvent.change(await screen.findByTestId('studio-option-text-1'), { target: { value: 'Bravo' } })

    const correctSelect = screen.getByTestId('studio-correct-select')
    fireEvent.change(correctSelect, { target: { value: 'b' } })

    fireEvent.click(screen.getByTestId('studio-add-question-submit'))

    await waitFor(() => {
      expect(api.createQuestionBankQuestion).toHaveBeenCalledWith(
        'c1',
        'qb1',
        expect.objectContaining({
          promptText: 'New published-bank question',
          optionsJson: [
            { key: 'a', text: 'Alpha' },
            { key: 'b', text: 'Bravo' },
          ],
          correctOptionKey: 'b',
        }),
      )
    })
  })

  it('ignores stale reload results when bankId changes during fetch', async () => {
    let resolveQb1Questions!: (rows: Awaited<ReturnType<typeof api.listQuestionBankQuestions>>) => void
    const staleQuestion = {
      questionId: 'q-stale',
      status: 'DRAFT' as const,
      promptText: 'Stale QB1 prompt only',
      optionsJson: [
        { key: 'a', text: 'A' },
        { key: 'b', text: 'B' },
      ],
      correctOptionKey: 'a',
    }
    const freshQuestion = {
      questionId: 'q-fresh',
      status: 'DRAFT' as const,
      promptText: 'Fresh QB2 prompt',
      optionsJson: [
        { key: 'a', text: 'A' },
        { key: 'b', text: 'B' },
      ],
      correctOptionKey: 'a',
    }

    api.listCourseQuestionBanks.mockResolvedValue([
      { questionBankId: 'qb1', name: 'Bank 1', status: 'DRAFT' },
      { questionBankId: 'qb2', name: 'Bank 2', status: 'DRAFT' },
    ])
    api.listQuestionBankQuestions.mockImplementation((_courseId, bankId) => {
      if (bankId === 'qb1') {
        return new Promise((resolve) => {
          resolveQb1Questions = resolve
        })
      }
      return Promise.resolve([freshQuestion])
    })

    const view = renderStudio()
    mockRouteParams.bankId = 'qb2'
    view.rerender(studioTree(['/courses/c1/question-banks/qb2']))

    await waitFor(() => {
      expect(screen.getByText('Fresh QB2 prompt')).toBeTruthy()
    })

    resolveQb1Questions([staleQuestion])
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(screen.queryByText('Stale QB1 prompt only')).toBeNull()
  })

  it('uses RS palette on settled question bank studio view (no legacy Tailwind color utilities)', async () => {
    const { container } = renderStudio()

    await screen.findByTestId('question-bank-studio-loaded')
    expect(document.querySelector('.animate-pulse')).toBeNull()

    expectRsPaletteOnRoot(container.firstElementChild)
  })
})
