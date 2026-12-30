import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import Composer from '@/components/composer/Composer.vue'
import { toComposerVm, type ComposerVmInput } from '@/vm/composer'

/** The prototype's own catalog order, through the real mapper. */
function vm(overrides: Partial<ComposerVmInput> = {}) {
  return toComposerVm({
    text: '',
    sources: [
      { name: 'juya', label: 'Juya', kind: 'juya', default: true, health: 'unchecked' },
      {
        name: 'github',
        label: 'GitHub',
        kind: 'github',
        default: false,
        health: 'unchecked',
      },
    ],
    selected: ['juya'],
    errors: {},
    busy: false,
    notice: 'none',
    ref: null,
    countsSeen: true,
    ...overrides,
  })
}

describe('composer scope chip', () => {
  const entry = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }

  it('names a research scope, with an icon, and removes it with a specific label', async () => {
    const wrapper = mount(Composer, { props: { vm: vm({ ref: entry, scope: 'research' }) } })
    const chip = wrapper.get('[data-od-id="composer-ref-chip"]')

    expect(chip.text()).toContain('Research ·')
    expect(chip.text()).toContain('d15 #3')
    expect(chip.text()).toContain('NVIDIA/OpenShell')
    expect(chip.classes()).toContain('scope-research')
    expect(chip.get('button').attributes('aria-label')).toBe(
      'Remove Research scope: d15 #3 NVIDIA/OpenShell',
    )
    await chip.get('button').trigger('click')
    expect(wrapper.emitted('removeRef')).toHaveLength(1)
  })

  it('names a saved scope with a reference to its entry, and no record id', () => {
    const wrapper = mount(Composer, {
      props: { vm: vm({ ref: entry, scope: 'record', recordId: 'req-7' }) },
    })
    const chip = wrapper.get('[data-od-id="composer-ref-chip"]')

    expect(chip.text()).toContain('Saved research · re:')
    expect(chip.text()).toContain('d15 #3')
    expect(chip.classes()).toContain('scope-saved')
    expect(chip.text()).not.toContain('req-7')
  })

  it('names an ask scope as Ask', () => {
    const wrapper = mount(Composer, { props: { vm: vm({ ref: entry, scope: 'ask' }) } })

    expect(wrapper.get('[data-od-id="composer-ref-chip"]').text()).toContain('Ask ·')
  })
})

describe('composer scope actions', () => {
  const entry = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }

  it('starts research, says what it reads, and disables sources with a reason', () => {
    const wrapper = mount(Composer, { props: { vm: vm({ ref: entry, scope: 'research' }) } })

    expect(wrapper.get('[data-od-id="send-button"]').text()).toBe('Start research')
    expect(wrapper.get('[data-od-id="scope-help"]').text()).toBe(
      'Reads the original source and approved docs. Up to 6 reads, about 90 seconds.',
    )
    expect(wrapper.get('[data-src="juya"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-od-id="sources-off-reason"]').text()).toBe(
      'Sources aren’t used for research',
    )
    expect(wrapper.get('.c-hint').text()).toContain('Enter to start research')
  })

  it('asks a saved question and says nothing is fetched', () => {
    const wrapper = mount(Composer, {
      props: { vm: vm({ ref: entry, scope: 'record', recordId: 'req-7' }) },
    })

    expect(wrapper.get('[data-od-id="send-button"]').text()).toBe('Ask')
    expect(wrapper.get('[data-od-id="scope-help"]').text()).toBe(
      'Answers from saved evidence. Nothing is fetched.',
    )
    expect(wrapper.get('[data-od-id="sources-off-reason"]').text()).toBe(
      'Sources aren’t used for saved evidence',
    )
  })

  it('keeps Send and the plain hint for an ask scope', () => {
    const wrapper = mount(Composer, { props: { vm: vm({ ref: entry, scope: 'ask' }) } })

    expect(wrapper.get('[data-od-id="send-button"]').text()).toBe('Send')
    expect(wrapper.find('[data-od-id="scope-help"]').exists()).toBe(false)
    expect(wrapper.find('[data-od-id="sources-off-reason"]').exists()).toBe(false)
    expect(wrapper.get('[data-src="juya"]').attributes('disabled')).toBeUndefined()
  })

  it('names the research action in the entry language', () => {
    const wrapper = mount(Composer, {
      props: {
        vm: vm({ ref: { ...entry, lang: 'zh-CN' }, scope: 'research' }),
      },
    })

    expect(wrapper.get('[data-od-id="send-button"]').text()).toBe('开始研究')
  })
})

describe('composer keyboard', () => {
  it('sends on Enter', async () => {
    const wrapper = mount(Composer, { props: { vm: vm() } })

    await wrapper.get('#msg').trigger('keydown', { key: 'Enter' })

    expect(wrapper.emitted('send')).toHaveLength(1)
  })

  it('keeps Shift+Enter as a newline', async () => {
    const wrapper = mount(Composer, { props: { vm: vm() } })

    await wrapper.get('#msg').trigger('keydown', { key: 'Enter', shiftKey: true })

    expect(wrapper.emitted('send')).toBeUndefined()
  })

  it('ignores Enter while an IME composition is open', async () => {
    const wrapper = mount(Composer, { props: { vm: vm() } })

    wrapper
      .get('#msg')
      .element.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true }),
      )

    expect(wrapper.emitted('send')).toBeUndefined()
  })
})

describe('composer source counts', () => {
  it('has no per-source count stepper', () => {
    const wrapper = mount(Composer, { props: { vm: vm() } })

    expect(wrapper.find('#per-n').exists()).toBe(false)
    expect(wrapper.find('[data-od-id="items-per-source"]').exists()).toBe(false)
  })

  it('opens that source settings from its gear', async () => {
    const wrapper = mount(Composer, { props: { vm: vm() } })

    await wrapper.get('[data-od-id="source-settings-github"]').trigger('click')

    expect(wrapper.emitted('openSettings')).toEqual([['github']])
  })

  it('shows the global count notice until it is dismissed', async () => {
    const wrapper = mount(Composer, { props: { vm: vm({ countsSeen: false }) } })
    const notice = wrapper.get('[data-od-id="source-count-notice"]')

    expect(notice.text()).toContain(
      'New requests use the global source counts from Settings, initially 5 per source.',
    )
    await notice.get('[aria-label="Dismiss notice"]').trigger('click')
    expect(wrapper.emitted('dismissCounts')).toHaveLength(1)
  })
})

describe('composer latest context notice', () => {
  const notice = '[data-od-id="latest-context-notice"]'

  it('sits in the dock, after the count notice and directly above the form', () => {
    const wrapper = mount(Composer, {
      props: { vm: vm({ countsSeen: false }), contextRef: 'd16' },
    })
    const note = wrapper.get(notice)

    expect(note.text()).toContain('the latest digest in this chat (d16)')
    expect(note.element.parentElement?.classList.contains('composer-dock')).toBe(true)
    expect(note.element.previousElementSibling?.getAttribute('data-od-id')).toBe(
      'source-count-notice',
    )
    expect(note.element.nextElementSibling?.matches('form.composer')).toBe(true)
  })

  it('is hidden while an entry is selected, and without a context', () => {
    const entry = { digestId: 15, rank: 3, title: 'NVIDIA/OpenShell' }
    const selected = mount(Composer, { props: { vm: vm({ ref: entry }), contextRef: 'd16' } })
    const none = mount(Composer, { props: { vm: vm(), contextRef: null } })

    expect(selected.find(notice).exists()).toBe(false)
    expect(none.find(notice).exists()).toBe(false)
  })

  it('asks to dismiss the notice', async () => {
    const wrapper = mount(Composer, { props: { vm: vm(), contextRef: 'd16' } })

    await wrapper.get(`${notice} [aria-label="Dismiss notice"]`).trigger('click')

    expect(wrapper.emitted('dismissContext')).toHaveLength(1)
  })
})

describe('composer busy state', () => {
  it('disables the sources and Send, and offers Cancel', async () => {
    const wrapper = mount(Composer, { props: { vm: vm({ busy: true, notice: 'running' }) } })

    expect(wrapper.get('[data-od-id="send-button"]').attributes('disabled')).toBeDefined()
    expect(
      wrapper
        .findAll('[data-od-id="source-checkboxes"] input')
        .every((input) => input.attributes('disabled') !== undefined),
    ).toBe(true)
    expect(wrapper.find('#per-n').exists()).toBe(false)
    expect(wrapper.find('[data-od-id="cancel-request"]').exists()).toBe(true)
    expect(wrapper.get('[data-od-id="busy-notice"]').text()).toContain(
      'You can draft your next message.',
    )
    // Drafting continues while the request runs, as the notice promises.
    expect(wrapper.get('#msg').attributes('disabled')).toBeUndefined()
  })

  it('shows the reconnect copy while polling a dropped stream', () => {
    const wrapper = mount(
      Composer,
      { props: { vm: vm({ busy: true, notice: 'reconnecting' }) } },
    )

    expect(wrapper.get('[data-od-id="busy-notice"]').text()).toContain(
      'Reconnecting to the running request',
    )
  })

  it('says the conversation did not load, and disables Send', () => {
    const wrapper = mount(Composer, { props: { vm: vm({ loadFailed: true }) } })

    const notice = wrapper.get('[data-od-id="load-failed-notice"]')
    expect(notice.attributes('role')).toBe('status')
    expect(notice.text()).toContain("This conversation didn't load. Retry above before sending.")

    const send = wrapper.get('[data-od-id="send-button"]')
    expect(send.attributes('disabled')).toBeDefined()
    expect(send.attributes('aria-disabled')).toBe('true')
  })

  it('names the Juya confirmation when a send waits on it', () => {
    const wrapper = mount(Composer, { props: { vm: vm({ confirmPending: true }) } })

    const notice = wrapper.get('[data-od-id="confirm-pending-notice"]')
    expect(notice.attributes('role')).toBe('alert')
    expect(notice.text()).toContain(
      'Not sent. Continue or cancel the Juya request above first.',
    )
  })

  it('reports that a cancelled confirmation left nothing behind', () => {
    const note = 'Cancelled. No digest was written, and your request is back in the composer.'
    const wrapper = mount(Composer, { props: { vm: vm({ confirmCancelled: note }) } })

    const notice = wrapper.get('[data-od-id="confirm-cancelled-notice"]')
    expect(notice.attributes('role')).toBe('status')
    expect(notice.text()).toContain(note)
    expect(notice.find('.ic').exists()).toBe(true)
  })

  it('offers Settings from the counts notice', async () => {
    const wrapper = mount(Composer, { props: { vm: vm({ countsSeen: false }) } })

    const note = wrapper.get('[data-od-id="source-count-notice"]')
    await note.get('button.link-btn').trigger('click')

    expect(wrapper.emitted('openSettings')).toEqual([[null]])
  })

  it('shows the blocked notice with no Cancel when the send was refused', () => {
    const wrapper = mount(Composer, { props: { vm: vm({ notice: 'blocked' }) } })

    expect(wrapper.get('[data-od-id="busy-blocked-notice"]').text()).toContain('Not sent.')
    expect(wrapper.find('[data-od-id="cancel-request"]').exists()).toBe(false)
  })

  it('lists one error per failing rule', () => {
    const wrapper = mount(
      Composer,
      {
        props: {
          vm: vm({
            errors: {
              text: 'Type a question or topic first.',
              sources: 'Select at least one source.',
            },
          }),
        },
      },
    )

    expect(wrapper.get('[data-od-id="validation-errors"]').findAll('.err-msg')).toHaveLength(2)
  })
})

describe('composer source health', () => {
  function healthVm(githubHealth: 'auth_error' | 'stale' | 'ok') {
    return vm({
      sources: [
        { name: 'juya', label: 'Juya', kind: 'juya', default: true, health: 'unchecked' },
        { name: 'github', label: 'GitHub', kind: 'github', default: false, health: githubHealth },
      ],
    })
  }

  it('marks the source whose last check failed and explains it', () => {
    const wrapper = mount(Composer, { props: { vm: healthVm('auth_error') } })

    const github = wrapper.get('[data-src="github"]').element.closest('.src-item')
    expect(github?.querySelector('.pip')).not.toBeNull()
    expect(github?.querySelector('.tip')?.textContent).toContain(
      'Last check: authentication error.',
    )
    const juya = wrapper.get('[data-src="juya"]').element.closest('.src-item')
    expect(juya?.querySelector('.pip')).toBeNull()
    expect(wrapper.get('[data-src="github"]').attributes('aria-describedby')).toBe(
      'src-tip-github',
    )
  })

  it('says health is unchecked since the credential changed', () => {
    const wrapper = mount(Composer, { props: { vm: healthVm('stale') } })

    expect(
      wrapper.get('[data-src="github"]').element.closest('.src-item')?.querySelector('.tip')
        ?.textContent,
    ).toContain('Not checked since update.')
  })

  it('shows no pip when the health is ok', () => {
    const wrapper = mount(Composer, { props: { vm: healthVm('ok') } })

    expect(
      wrapper.get('[data-src="github"]').element.closest('.src-item')?.querySelector('.pip'),
    ).toBeNull()
  })
})
