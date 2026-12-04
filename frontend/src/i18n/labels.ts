/**
 * Digest content and card chrome labels, in English or Simplified Chinese.
 *
 * Only the digest reply and its cards use these. The app shell, sidebar and
 * Settings stay English, and collected text (titles, quotes, model names) is
 * never translated.
 */

export type UiLang = 'en' | 'zh-CN'

/** Language for one entry: its saved language, else the legacy default by source. */
export function entryLang(outputLanguage: string | null | undefined, sourceKind: string): UiLang {
  if (outputLanguage === 'en' || outputLanguage === 'zh-CN') {
    return outputLanguage
  }
  return sourceKind === 'juya' || sourceKind === 'zhihu' ? 'zh-CN' : 'en'
}

/** A digest is Chinese only when every entry in it is Chinese. */
export function digestLang(langs: readonly UiLang[]): UiLang {
  return langs.length > 0 && langs.every((lang) => lang === 'zh-CN') ? 'zh-CN' : 'en'
}

const EN = {
  digestHead: 'Digest',
  digestMeta: '{items} items · {returned} of {total} sources returned results',
  item: 'item',
  items: 'items',
  connectorSuffix: ' connector: ',
  windowPrefix: ': ',
  settingsFor: '{label} settings',
  runAgain: 'Run again',
  repeatHelp:
    'Repeats the request behind {ref}: {summary}. Sources, counts, timeframe and language come from that request, not from current Settings.',
  summary: 'Summary',
  whyItMatters: 'Why it matters',
  background: 'Background',
  expand: 'Show details',
  collapse: 'Hide details',
  deepDive: 'Deep dive',
  research: 'Research',
  deepDivePrompt: 'Deep dive: {title}',
  askAbout: 'Ask about this',
  researchPlaceholder: 'Ask one question about {ref}…',
  savedPlaceholder: 'Ask about this saved research…',
  scopeAsk: 'Ask',
  scopeResearch: 'Research',
  scopeSaved: 'Saved research',
  scopeMore: 'Research continued',
  readMoreAction: 'Read more sources',
  reanswerAction: 'Re-answer from saved evidence',
  researchCancelled: 'Research cancelled{at}.',
  replyCancelled: 'Reply cancelled{at}.',
  noResearchRecord: ' No research record was saved.',
  savedUnchanged: ' Nothing was fetched and the saved research is unchanged.',
  unavailableTokenizerLead: 'Research couldn’t start.',
  unavailableTokenizerRest:
    ' The model’s tokenizer could not be loaded, so the run can’t be kept within its limits. No investigation was started and no record was saved.',
  unavailableModelLead: 'Research isn’t available with this model.',
  unavailableModelRest:
    ' The configured model can’t be accounted for, so the run can’t be kept within its limits. No investigation was started and no record was saved.',
  tryAgain: 'Try again',
  openSettingsButton: 'Open Settings',
  scopeRemove: 'Remove {scope} scope: {ref}',
  scopeHelpResearch: 'Reads the original source and approved docs. Up to 6 reads, about 90 seconds.',
  scopeHelpSaved: 'Answers from saved evidence. Nothing is fetched.',
  researchRunning: 'Researching',
  researchRunningSaved: 'Answering from saved evidence',
  researchRunLine: 'Reading the original source and approved docs. Usually under 90 seconds.',
  researchRunSavedLine: 'Nothing is fetched.',
  startResearch: 'Start research',
  askButton: 'Ask',
  relatedChip: 'Related: #{n}',
  relatedAria: 'Related: entry #{n} names the same model',
  relatedLoading: 'Loading earlier messages',
  relatedUnavailable: 'That related entry is not in this conversation.',
  relatedRetry: 'Could not load earlier messages. Try again.',
  newModel: 'New model',
  freeTokenPricing: 'Free token pricing',
  specContext: 'Context',
  specInput: 'Input / 1M tokens',
  specOutput: 'Output / 1M tokens',
  githubToday: '+{n} today',
  leadStory: 'Lead story',
  hfRank: 'Rank',
  hfModel: 'Model',
  hfLink: 'Link',
  hfTrending: 'Trending',
  hfDownloads: '30-day downloads',
  hfLikes: 'Likes',
  hfPipeline: 'Pipeline',
  hfVariants: 'Variants',
  hfActions: 'Actions',
  hfOpen: 'Open {id} on Hugging Face',
  hfDeepAria: 'Deep dive: {title}',
  hfAskAria: 'Ask about this: {title}',
  hfResearchAria: 'Research: {title}',
  hfNone: 'None reported',
  hfNote:
    'Trending score and downloads from the Hugging Face Hub API. “—” means no base model is declared.',
  trendingModels: 'Trending models',
  trendingRepos: 'Trending repositories',
  modelsYouCanCall: 'Models you can call',
  noItems: 'Connector returned no items for this request. Other sources completed normally.',
  perSource: '{n} per source',
  allStories: 'all stories',
  countOf: '{got} of {cap}',
  allCount: 'all',
  sourceSeparator: ', ',
  tfToday: 'today',
  tfThisWeek: 'this week',
  tfLast7Days: 'last 7 days',
  tfThisMonth: 'this month',
  tfLatest: 'latest',
  windowNotice:
    'No models matched the requested window; showing matching listings from the last 7 days instead.',
} as const

export type LabelKey = keyof typeof EN

const ZH: Record<LabelKey, string> = {
  digestHead: '早报',
  digestMeta: '{items} 条 · {returned}/{total} 个来源有结果',
  item: '项',
  items: '项',
  connectorSuffix: ' 连接器：',
  windowPrefix: '：',
  settingsFor: '{label} 设置',
  runAgain: '重新运行',
  repeatHelp:
    '重复 {ref} 对应的请求：{summary}。来源、数量、时间范围和语言均来自该请求，而非当前设置。',
  summary: '摘要',
  whyItMatters: '为什么重要',
  background: '背景知识',
  expand: '展开详情',
  collapse: '收起详情',
  deepDive: '深入了解',
  research: '研究这条',
  deepDivePrompt: '深入了解：{title}',
  askAbout: '追问这条',
  researchPlaceholder: '就 {ref} 提一个问题…',
  savedPlaceholder: '就这次已存研究提问…',
  scopeAsk: 'Ask',
  scopeResearch: '研究',
  scopeSaved: '已存研究',
  scopeMore: '继续研究',
  readMoreAction: '读取更多来源',
  reanswerAction: '依据已存证据重新回答',
  researchCancelled: '研究已{at}取消。',
  replyCancelled: '回答已{at}取消。',
  noResearchRecord: '没有保存研究记录。',
  savedUnchanged: '没有抓取任何内容，已存研究未改动。',
  unavailableTokenizerLead: '无法开始研究。',
  unavailableTokenizerRest:
    '模型的分词器未能加载，无法保证不超出限额。没有开始研究，也没有保存记录。',
  unavailableModelLead: '当前模型无法用于研究。',
  unavailableModelRest:
    '无法统计所配置模型的用量，不能保证不超出限额。没有开始研究，也没有保存记录。',
  tryAgain: '重试',
  openSettingsButton: '打开设置',
  scopeRemove: '移除{scope}范围：{ref}',
  scopeHelpResearch: '读取原始来源和许可的文档。最多 6 次读取，约 90 秒。',
  scopeHelpSaved: '依据已保存的证据回答，不会抓取任何内容。',
  researchRunning: '正在研究',
  researchRunningSaved: '正在依据已存证据回答',
  researchRunLine: '正在读取原始来源和许可的文档，通常不到 90 秒。',
  researchRunSavedLine: '不会抓取任何内容。',
  startResearch: '开始研究',
  askButton: '提问',
  relatedChip: '相关：#{n}',
  relatedAria: '相关：第 {n} 条指向同一模型',
  relatedLoading: '正在加载更早的消息',
  relatedUnavailable: '这条相关内容不在当前对话中。',
  relatedRetry: '无法加载更早的消息，请重试。',
  newModel: '新模型',
  freeTokenPricing: '免费 token 定价',
  specContext: '上下文',
  specInput: '输入 / 每百万 tokens',
  specOutput: '输出 / 每百万 tokens',
  githubToday: '今日 +{n}',
  leadStory: '头条',
  hfRank: '排名',
  hfModel: '模型',
  hfLink: '链接',
  hfTrending: '热度',
  hfDownloads: '30 天下载',
  hfLikes: '点赞',
  hfPipeline: '任务类型',
  hfVariants: '变体',
  hfActions: '操作',
  hfOpen: '在 Hugging Face 打开 {id}',
  hfDeepAria: '深入了解：{title}',
  hfAskAria: '追问：{title}',
  hfResearchAria: '研究：{title}',
  hfNone: '未提供',
  hfNote: '热度与下载量来自 Hugging Face Hub API。“—”表示未声明基础模型。',
  trendingModels: '热门模型',
  trendingRepos: '热门仓库',
  modelsYouCanCall: '可调用的模型',
  noItems: '本次请求没有返回条目，其他来源已正常完成。',
  perSource: '每个来源 {n} 条',
  allStories: '全部',
  countOf: '{got}/{cap}',
  allCount: '全部',
  sourceSeparator: '、',
  tfToday: '今天',
  tfThisWeek: '本周',
  tfLast7Days: '近 7 天',
  tfThisMonth: '本月',
  tfLatest: '最新',
  windowNotice: '所选时间范围内没有匹配的模型，已改为显示近 7 天的匹配列表。',
}

/** Timeframes the backend resolves, by their stored token. */
const TIMEFRAME_KEYS: Record<string, LabelKey> = {
  today: 'tfToday',
  this_week: 'tfThisWeek',
  last_7_days: 'tfLast7Days',
  this_month: 'tfThisMonth',
  latest: 'tfLatest',
}

/** A timeframe as it was written, in the given language; unknown ones pass through. */
export function timeframeLabel(timeframe: string, lang: UiLang = 'en'): string {
  const key = TIMEFRAME_KEYS[timeframe]
  return key === undefined ? timeframe : t(lang, key)
}

/** Label for a key, with `{name}` placeholders filled from `vars`. */
export function t(lang: UiLang, key: LabelKey, vars: Record<string, string | number> = {}): string {
  const table: Record<LabelKey, string> = lang === 'zh-CN' ? ZH : EN
  return table[key].replace(/\{(\w+)\}/g, (_, name: string) => String(vars[name] ?? `{${name}}`))
}
