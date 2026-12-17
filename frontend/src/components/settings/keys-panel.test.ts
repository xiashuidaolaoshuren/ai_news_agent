import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import KeysPanel from '@/components/settings/KeysPanel.vue'
import type { KeysVm } from '@/vm/settings'

function keysVm(overrides: Partial<KeysVm> = {}): KeysVm {
  return {
    readOnly: false,
    llmUnreadable: false,
    draft: {
      llmKey: '',
      llmUrl: '',
      llmModel: '',
      github: '',
      hf: '',
      zhihu: '',
      bilibiliSessdata: '',
      bilibiliBiliJct: '',
      bilibiliBuvid3: '',
    },
    rows: {
      OPENAI_API_KEY: { status: 'app', last4: 'a1b2', version: 'v1' },
      OPENAI_BASE_URL: { status: 'env', last4: null, version: 'v1' },
      OPENAI_MODEL: { status: 'none', last4: null, version: null },
      GITHUB_TOKEN: { status: 'env', last4: '9f3c', version: 'v1' },
      HUGGINGFACE_TOKEN: { status: 'none', last4: null, version: null },
      ZHIHU_ACCESS_SECRET: { status: 'env', last4: '4d2e', version: 'v1' },
      BILIBILI_SESSDATA: { status: 'none', last4: null, version: null },
      BILIBILI_BILI_JCT: { status: 'none', last4: null, version: null },
      BILIBILI_BUVID3: { status: 'none', last4: null, version: null },
    },
    messages: {},
    results: {},
    testing: null,
    githubAuthError: false,
    llmConfig: {
      state: 'active',
      model: { value: 'env-model', source: 'environment' },
      baseUrl: { value: 'https://env.example/v1', source: 'environment' },
    },
    ...overrides,
  }
}

describe('KeysPanel', () => {
  it('shows status and last4 but never a stored value', () => {
    const wrapper = mount(KeysPanel, { props: { vm: keysVm() } })

    expect(wrapper.text()).toContain('Saved in app')
    expect(wrapper.text()).toContain('…a1b2')
    expect(wrapper.text()).toContain('Environment')
    expect(wrapper.text()).toContain('Not set')
    expect(wrapper.text()).toContain('Fields are write-only')
    const inputs = wrapper.findAll('input')
    expect(inputs.length).toBeGreaterThan(0)
    expect(inputs.every((input) => (input.element as HTMLInputElement).value === '')).toBe(true)
  })

  it('disables every write in read-only mode and explains the missing key', () => {
    const wrapper = mount(KeysPanel, {
      props: { vm: keysVm({ readOnly: true }) },
    })

    expect(wrapper.find('[data-od-id="keys-read-only"]').exists()).toBe(true)
    expect(
      wrapper.findAll('input').every((input) => (input.element as HTMLInputElement).disabled),
    ).toBe(true)
    expect(
      wrapper.findAll('button').filter((button) => button.text() === 'Save').length,
    ).toBeGreaterThan(0)
    expect(
      wrapper
        .findAll('button')
        .filter((button) => /^Save/.test(button.text()))
        .every((button) => (button.element as HTMLButtonElement).disabled),
    ).toBe(true)
  })

  it('tests configured readable credentials while writes are locked', async () => {
    const wrapper = mount(KeysPanel, {
      props: { vm: keysVm({ readOnly: true }) },
    })

    const ghTest = wrapper.get('[data-od-id="test-GITHUB_TOKEN"]')
    expect((ghTest.element as HTMLButtonElement).disabled).toBe(false)
    await ghTest.trigger('click')
    expect(wrapper.emitted('test')).toEqual([['GITHUB_TOKEN']])

    expect(
      (wrapper.get('[data-od-id="test-HUGGINGFACE_TOKEN"]').element as HTMLButtonElement)
        .disabled,
    ).toBe(true)
    expect(
      (wrapper.get('[data-od-id="test-llm"]').element as HTMLButtonElement).disabled,
    ).toBe(false)
    expect(wrapper.text()).toContain('<database>.key')
    expect(wrapper.text()).toContain('AI_NEWS_AGENT_SECRET_KEY')
  })

  it('keeps testing disabled for unreadable or in-flight credentials', () => {
    const vm = keysVm({ readOnly: true })
    const unreadable = mount(KeysPanel, {
      props: {
        vm: keysVm({
          readOnly: true,
          rows: {
            ...vm.rows,
            GITHUB_TOKEN: { status: 'bad', last4: null, version: 'v2' },
            OPENAI_API_KEY: { status: 'none', last4: null, version: null },
          },
        }),
      },
    })
    expect(
      (unreadable.get('[data-od-id="test-GITHUB_TOKEN"]').element as HTMLButtonElement)
        .disabled,
    ).toBe(true)
    expect(
      (unreadable.get('[data-od-id="test-llm"]').element as HTMLButtonElement).disabled,
    ).toBe(true)

    const inFlight = mount(KeysPanel, {
      props: { vm: keysVm({ testing: 'GITHUB_TOKEN' }) },
    })
    expect(
      (inFlight.get('[data-od-id="test-GITHUB_TOKEN"]').element as HTMLButtonElement)
        .disabled,
    ).toBe(true)
  })

  it('shows the unreadable override with a clear action', async () => {
    const wrapper = mount(KeysPanel, {
      props: { vm: keysVm({ llmUnreadable: true }) },
    })

    expect(wrapper.find('[data-od-id="keys-unreadable-override"]').exists()).toBe(true)
    await wrapper.find('[data-od-id="clear-override"]').trigger('click')

    expect(wrapper.emitted('clearOverride')).toHaveLength(1)
  })

  it('saves the LLM triple and tests the LLM key', async () => {
    const wrapper = mount(KeysPanel, { props: { vm: keysVm() } })

    await wrapper.find('[data-od-id="save-llm"]').trigger('click')
    await wrapper.find('[data-od-id="test-llm"]').trigger('click')

    expect(wrapper.emitted('saveLlm')).toHaveLength(1)
    expect(wrapper.emitted('test')).toEqual([['llm']])
    expect(wrapper.text()).toContain('The check may incur a small charge')
  })

  it('shows OPENAI_API_KEY in the unreadable override alert', () => {
    const wrapper = mount(KeysPanel, {
      props: { vm: keysVm({ llmUnreadable: true }) },
    })

    expect(wrapper.text()).toContain('OPENAI_API_KEY')
    expect(wrapper.text()).not.toContain('LLM_API_KEY')
  })

  it('shows the resolved LLM model and base URL with separate field sources', () => {
    const wrapper = mount(KeysPanel, {
      props: {
        vm: keysVm({
          llmConfig: {
            state: 'active',
            model: { value: 'saved-model', source: 'saved' },
            baseUrl: { value: 'https://llm.example:8443/v1', source: 'environment' },
          },
        }),
      },
    })

    const summary = wrapper.get('[data-od-id="keys-llm-effective"]')
    expect(summary.text()).toContain('Currently resolved LLM')
    expect(summary.text()).toContain('saved-model')
    expect(summary.text()).toContain('Saved in app')
    expect(summary.text()).toContain('https://llm.example:8443/v1')
    expect(summary.text()).toContain('Environment')
    expect(wrapper.text()).toContain('Leave Base URL or Model blank to clear that saved override')
    const inputs = wrapper.findAll('#key-llmKey, #key-llmUrl, #key-llmModel')
    expect(inputs).toHaveLength(3)
    expect(inputs.every((input) => (input.element as HTMLInputElement).value === '')).toBe(true)
  })

  it('does not show real model or endpoint details in fake or unconfigured states', () => {
    for (const [state, text] of [
      ['fake', 'Fake mode is active'],
      ['unconfigured', 'No active LLM is configured'],
      ['unreadable', 'can’t be read'],
    ] as const) {
      const wrapper = mount(KeysPanel, {
        props: {
          vm: keysVm({
            llmConfig: {
              state,
              model: { value: null, source: 'unavailable' },
              baseUrl: { value: null, source: 'unavailable' },
            },
          }),
        },
      })
      const summary = wrapper.get('[data-od-id="keys-llm-effective"]')
      expect(summary.text()).toContain(text)
      expect(summary.text()).not.toContain('gpt-4o-mini')
      expect(summary.text()).not.toContain('OpenAI SDK')
    }
  })

  it('shows no status chip on LLM base URL or model rows', () => {
    const wrapper = mount(KeysPanel, { props: { vm: keysVm() } })

    const urlRow = wrapper.get('[data-od-id="key-row-llmUrl"]')
    const modelRow = wrapper.get('[data-od-id="key-row-llmModel"]')
    expect(urlRow.find('.chip').exists()).toBe(false)
    expect(modelRow.find('.chip').exists()).toBe(false)
  })

  it('shows a test result as the sanitized reason', () => {
    const wrapper = mount(KeysPanel, {
      props: {
        vm: keysVm({
          results: {
            llm: { result: 'auth_error', reason: 'The provider rejected the key.' },
          },
        }),
      },
    })

    expect(wrapper.text()).toContain('Test failed: The provider rejected the key.')
  })

  it('replaces the test hint with the result, as the prototype does', () => {
    const before = mount(KeysPanel, { props: { vm: keysVm() } })
    expect(before.text()).toContain(
      'Sends one short request to the model. The check may incur a small charge.',
    )

    const after = mount(KeysPanel, {
      props: {
        vm: keysVm({ results: { llm: { result: 'ok', reason: '' } } }),
      },
    })
    expect(after.text()).toContain('Connection OK. The model replied.')
    expect(after.text()).not.toContain('Sends one short request to the model.')
  })

  it('reports a source key success without mentioning a model', () => {
    const wrapper = mount(KeysPanel, {
      props: {
        vm: keysVm({ results: { GITHUB_TOKEN: { result: 'ok', reason: '' } } }),
      },
    })

    const row = wrapper.get('[data-od-id="key-row-github"]')
    expect(row.text()).toContain('Connection OK. The source accepted the token.')
    expect(row.text()).not.toContain('model')
  })

  it('labels the Zhihu credential as an access secret', () => {
    const wrapper = mount(KeysPanel, { props: { vm: keysVm() } })

    const row = wrapper.get('[data-od-id="key-row-zhihu"]')
    expect(row.text()).toContain('Zhihu access secret')
    expect(row.get('input').attributes('placeholder')).toBe('Enter a new access secret')
  })

  it('keeps the Bilibili credential group visible while hidden from discovery', () => {
    const wrapper = mount(KeysPanel, { props: { vm: keysVm() } })

    expect(wrapper.find('[data-od-id="keys-bilibili-group"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-od-id^="key-row-bilibili"]')).toHaveLength(3)
    expect(wrapper.text()).toContain('Hidden from source selection')
    expect(wrapper.findAll('input')).toHaveLength(9)
  })

  it('saves each source credential on its own and keeps Bilibili editable', async () => {
    const wrapper = mount(KeysPanel, { props: { vm: keysVm() } })

    await wrapper
      .find('[data-od-id="key-row-github"] button')
      .trigger('click')
    await wrapper.find('[data-od-id="key-row-bilibiliSessdata"] button').trigger('click')

    expect(wrapper.emitted('saveKey')).toEqual([['github'], ['bilibiliSessdata']])
    expect(
      wrapper.findAll('[data-od-id^="key-row-bilibili"]').every(
        (row) => !row.find('[data-od-id="test-BILIBILI_SESSDATA"]').exists(),
      ),
    ).toBe(true)
  })

  it('jumps to the GitHub source section only when the last check failed', async () => {
    const ok = mount(KeysPanel, { props: { vm: keysVm() } })
    expect(ok.find('[data-od-id="github-auth-link"]').exists()).toBe(false)

    const failed = mount(KeysPanel, {
      props: { vm: keysVm({ githubAuthError: true }) },
    })
    await failed.find('[data-od-id="github-auth-link"]').trigger('click')
    expect(failed.emitted('gotoSource')).toEqual([['github']])
  })

  it('reports typed values as the draft changes', async () => {
    const wrapper = mount(KeysPanel, { props: { vm: keysVm() } })

    await wrapper.find('#key-github').setValue('ghp_new')

    expect(wrapper.emitted('updateDraft')).toEqual([['github', 'ghp_new']])
  })
})
