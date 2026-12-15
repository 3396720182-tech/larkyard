import { deepMaskEmails } from './mask-email';
import type { Block, RunState, ToolEntry } from './run-state';
import { actionText, toolBodyMd, toolHeaderText } from './tool-render';

/** 飞书 standard_icon 里唯一会旋转的图标：卡片没有 CSS 动画，等待中的动效靠它。 */
const SPIN = { token: 'loading_outlined' };

const REASONING_MAX = 1500;
const COLLAPSE_TOOL_THRESHOLD = 3;

interface ToolGroup {
  kind: 'tools';
  tools: ToolEntry[];
}
interface TextGroup {
  kind: 'text';
  content: string;
}
type Group = ToolGroup | TextGroup;

export interface RunCardRenderOptions {
  signCallback?: (action: string) => string;
}

export function renderCard(state: RunState, options: RunCardRenderOptions = {}): object {
  const elements: object[] = [];

  if (state.reasoning.content) {
    elements.push(reasoningPanel(state.reasoning.content, state.reasoning.active));
  }

  for (const group of groupBlocks(state.blocks)) {
    if (group.kind === 'text') {
      if (group.content.trim()) {
        elements.push(markdown(group.content));
      }
    } else {
      elements.push(...renderToolGroup(group.tools, state.terminal !== 'running'));
    }
  }

  if (state.terminal === 'interrupted') {
    elements.push(noteMd('_⏹ 已被中断_'));
  } else if (state.terminal === 'idle_timeout') {
    const mins = state.idleTimeoutMinutes ?? 0;
    elements.push(noteMd(`_⏱ ${mins} 分钟无响应,已自动终止_`));
  } else if (state.terminal === 'error' && state.errorMsg) {
    elements.push(noteMd(`⚠️ agent 失败：${state.errorMsg}`));
  } else if (state.terminal === 'done' && elements.length === 0) {
    elements.push(noteMd('_（未返回内容）_'));
  }

  if (state.terminal === 'running') {
    if (state.footer) elements.push(footerStatus(state));
    elements.push(stopButton(options));
  }

  // Mask raw emails across every text field so the Feishu tenant audit doesn't
  // reject the (streamed) card with a 400 EMAIL_ADDRESS — see mask-email.ts.
  return deepMaskEmails({
    schema: '2.0',
    config: {
      streaming_mode: state.terminal === 'running',
      summary: { content: summaryText(state) },
    },
    // 卡片顶部的色条：进行中蓝色、完成绿色、出错红色。subtitle 写当前这一步，
    // 卡片折叠成一行时也能看到进度。
    header: cardHeader(state),
    body: { elements },
  });
}

function* groupBlocks(blocks: Block[]): Generator<Group> {
  let toolBuf: ToolEntry[] = [];
  for (const b of blocks) {
    if (b.kind === 'tool') {
      toolBuf.push(b.tool);
    } else {
      if (toolBuf.length > 0) {
        yield { kind: 'tools', tools: toolBuf };
        toolBuf = [];
      }
      yield { kind: 'text', content: b.content };
    }
  }
  if (toolBuf.length > 0) yield { kind: 'tools', tools: toolBuf };
}

function renderToolGroup(tools: ToolEntry[], finalized: boolean): object[] {
  if (tools.length === 0) return [];
  if (tools.length < COLLAPSE_TOOL_THRESHOLD) {
    return tools.map((t) => toolPanel(t, false));
  }
  if (finalized) {
    return [collapsedToolSummary(tools, true)];
  }
  // Running: collapse prior tools, keep latest visible.
  const prior = tools.slice(0, -1);
  const latest = tools[tools.length - 1];
  const out: object[] = [];
  if (prior.length > 0) out.push(collapsedToolSummary(prior, false));
  if (latest) out.push(toolPanel(latest, true));
  return out;
}

function reasoningPanel(content: string, active: boolean): object {
  const title = active ? '**正在思考**' : '**思考完成，点击查看**';
  return collapsiblePanel({
    title,
    expanded: active,
    border: 'grey',
    // 思考还在进行时标题前放旋转图标；想完了换成静态的大脑图标
    icon: active ? SPIN : { token: 'emoji_outlined' },
    body: truncate(content, REASONING_MAX),
  });
}

function toolPanel(tool: ToolEntry, expanded: boolean): object {
  return collapsiblePanel({
    title: panelTitle(tool),
    expanded,
    quiet: tool.status === 'done',
    border: tool.status === 'error' ? 'red' : tool.status === 'running' ? 'blue' : 'grey',
    // 进行中：旋转图标表示还在跑；做完了换成这一步自己的图标（读文件、跑命令各不相同）
    icon: tool.status === 'running' ? SPIN : { token: toolIconToken(tool) },
    body: toolBodyMd(tool) || '_无输出_',
  });
}

/** 工具种类对应的图标。只有 loading_outlined 会转，其余都是静态的。 */
function toolIconToken(tool: ToolEntry): string {
  switch (tool.name) {
    case 'Bash':
    case 'command_execution':
      return 'terminal_outlined';
    case 'Read':
      return 'file_outlined';
    case 'Edit':
    case 'MultiEdit':
    case 'NotebookEdit':
      return 'edit_outlined';
    case 'Write':
      return 'note_outlined';
    case 'Grep':
    case 'Glob':
      return 'search_outlined';
    case 'WebSearch':
    case 'WebFetch':
      return 'browser_outlined';
    case 'Agent':
    case 'Task':
      return 'member_outlined';
    default:
      return 'tool_outlined';
  }
}

/** 进行中的工具标题不带状态符号（符号由旋转图标承担）；结束的带 ✅ / ❌。 */
function panelTitle(tool: ToolEntry): string {
  return tool.status === 'running' ? actionText(tool) : toolHeaderText(tool);
}

/**
 * Render N tool calls as a single collapsed panel. **Body content is dropped**
 * — only the per-tool header line (icon + name + short summary) is kept.
 *
 * Why no bodies: with full input/output panels nested, the serialized JSON
 * can easily exceed Feishu's per-element size limit (~30KB), causing 400
 * errors that abort the entire card stream. Tool details are still in the
 * file log; users who really need them can `/doctor` to inspect.
 *
 * The latest-running tool, when applicable, is rendered separately via
 * `toolPanel(latest, true)` so live observation isn't sacrificed.
 */
function collapsedToolSummary(tools: ToolEntry[], finalized: boolean): object {
  const suffix = finalized ? '（已结束）' : '';
  const title = `**${tools.length} 个工具调用${suffix}**`;
  const headerList = tools.map((t) => `- ${toolHeaderText(t)}`).join('\n');
  return collapsiblePanel({
    title,
    expanded: false,
    border: 'grey',
    quiet: true,
    body: headerList,
  });
}

interface PanelOpts {
  title: string;
  expanded: boolean;
  border: 'grey' | 'red' | 'blue';
  /** 标题左侧的图标。进行中的面板传旋转的 loading，代替标题里的静态符号。 */
  icon?: { token: string };
  /** 已经结束的步骤：浅色边框、收紧内边距，让正在进行的那一步更突出。 */
  quiet?: boolean;
  body: string;
}

function collapsiblePanel(opts: PanelOpts): object {
  return {
    tag: 'collapsible_panel',
    expanded: opts.expanded,
    header: panelHeader(opts.title, opts.icon),
    border: { color: opts.quiet ? 'grey' : opts.border, corner_radius: opts.quiet ? '8px' : '5px' },
    vertical_spacing: '4px',
    padding: opts.quiet ? '4px 8px 4px 8px' : '8px 8px 8px 8px',
    elements: [{ tag: 'markdown', content: opts.body, text_size: 'notation' }],
  };
}

function panelHeader(titleMd: string, icon?: { token: string }): object {
  const spinning = icon?.token === SPIN.token;
  return {
    title: { tag: 'markdown', content: titleMd },
    vertical_align: 'center',
    padding: '4px 0px 4px 0px',
    icon: {
      tag: 'standard_icon',
      token: icon?.token ?? 'down-small-ccm_outlined',
      size: '16px 16px',
      ...(spinning ? { color: 'blue' } : {}),
    },
    icon_position: icon ? 'left' : 'follow_text',
    icon_expanded_angle: -180,
  };
}

function markdown(content: string): object {
  return { tag: 'markdown', content, text_size: 'normal' };
}

function noteMd(content: string): object {
  return { tag: 'markdown', content, text_size: 'notation' };
}

function stopButton(options: RunCardRenderOptions): object {
  const value: Record<string, unknown> = { cmd: 'stop' };
  if (options.signCallback) {
    value.__bridge_cb = true;
    value.bridge_token = options.signCallback('stop');
  }
  return {
    tag: 'button',
    text: { tag: 'plain_text', content: '终止' },
    type: 'danger',
    size: 'small',
    margin: '4px 0px 0px 0px',
    behaviors: [{ type: 'callback', value }],
  };
}

function footerStatus(state: RunState): object {
  return statusRow(footerText(state), footerIcon(state));
}

/** 页脚图标：思考和输出时转圈，调用工具时换成这一步的图标。 */
function footerIcon(state: RunState): string {
  if (state.footer !== 'tool_running') return SPIN.token;
  const latest = latestTool(state);
  return latest?.status === 'running' ? toolIconToken(latest) : SPIN.token;
}

/** 页脚的一行状态：图标加一句话。
 * 卡片里能挂 standard_icon 的只有按钮和面板头，所以用一个无边框按钮来放图标。
 * 不给它 behaviors：按钮一点就回传，回传进 dispatcher 会被当成一条命令，状态行不该这样。
 * 图标跟着这一步走：思考和写回复用旋转的 loading，调用工具用这一步自己的图标。 */
function statusRow(text: string, token: string = SPIN.token): object {
  return {
    tag: 'button',
    text: { tag: 'plain_text', content: text },
    type: 'primary_text',
    width: 'fill',
    icon: { tag: 'standard_icon', token, ...(token === SPIN.token ? { color: 'blue' } : {}) },
  };
}

function latestTool(state: RunState): ToolEntry | undefined {
  for (let i = state.blocks.length - 1; i >= 0; i--) {
    const b = state.blocks[i];
    if (b?.kind === 'tool') return b.tool;
  }
  return undefined;
}

function summaryText(state: RunState): string {
  if (state.terminal === 'interrupted') return '已中断';
  if (state.terminal === 'idle_timeout') return '已超时';
  if (state.terminal === 'error') return '出错';
  if (state.terminal === 'done') return '已完成';
  return footerText(state);
}

/** 卡片标题：色条按结果分，大字写当前这一步，小字写「正在回复」或结果概要。 */
function cardHeader(state: RunState): object {
  const running = state.terminal === 'running';
  const template = state.terminal === 'error' || state.terminal === 'idle_timeout' ? 'red'
    : state.terminal === 'interrupted' ? 'grey'
    : state.terminal === 'done' ? 'green' : 'blue';
  return {
    title: { tag: 'plain_text', content: running ? footerText(state) : summaryText(state) },
    subtitle: { tag: 'plain_text', content: subtitleText(state) },
    template,
    ...(running ? { icon: { tag: 'standard_icon', token: SPIN.token } } : {}),
  };
}

/** 标题下面的一行小字：进行中是固定的「正在回复」，结束了写做了多少步。 */
function subtitleText(state: RunState): string {
  if (state.terminal === 'running') return '正在回复';
  const tools = state.blocks.filter((b) => b.kind === 'tool').length;
  if (state.terminal === 'error') return state.errorMsg ? truncate(state.errorMsg, 60) : '回复失败';
  if (state.terminal === 'interrupted') return '回复被中断';
  if (state.terminal === 'idle_timeout') return `${state.idleTimeoutMinutes ?? 0} 分钟无响应`;
  return tools > 0 ? `用了 ${tools} 个工具` : '回复完成';
}

/** 页脚和卡片摘要共用的一句话：进行中的工具说正在做的那一步，其余按状态。 */
function footerText(state: RunState): string {
  if (state.footer === 'tool_running') {
    const latest = latestTool(state);
    return latest?.status === 'running' ? actionText(latest) : '正在调用工具';
  }
  if (state.footer === 'streaming') return '正在输出';
  return '正在思考';
}

function truncate(s: string, max: number): string {
  return s.length > max ? `${s.slice(0, max)}…` : s;
}
