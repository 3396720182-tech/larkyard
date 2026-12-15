import { describe, expect, it } from 'vitest';
import { renderCard } from '../../../src/card/run-renderer.js';
import { reduce, initialState, type RunState } from '../../../src/card/run-state.js';
import { renderText } from '../../../src/card/text-renderer.js';
import { toolHeaderText } from '../../../src/card/tool-render.js';
import type { AgentEvent } from '../../../src/agent/types.js';

function stateFrom(events: AgentEvent[]): RunState {
  return events.reduce((s, e) => reduce(s, e), initialState);
}

function card(events: AgentEvent[]): string {
  return JSON.stringify(renderCard(stateFrom(events)));
}

const running = (name: string, input: Record<string, unknown>): AgentEvent =>
  ({ type: 'tool_use', id: 't1', name, input });

describe('waiting motion', () => {
  it('spins a loading icon on the tool that is still running', () => {
    const json = card([running('Read', { file_path: '/repo/src/a.ts' })]);
    // 进行中的工具用官方旋转图标，而不是静态的 ⏳
    expect(json).toContain('loading_outlined');
    expect(json).not.toContain('⏳');
  });

  it('drops the spinner once the tool finishes', () => {
    const json = card([
      running('Read', { file_path: '/repo/src/a.ts' }),
      { type: 'tool_result', id: 't1', output: 'ok', isError: false },
    ]);
    // 工具做完后，旋转图标只该留在页脚（下一步还没开始，页脚回到「正在思考」），
    // 工具面板自己不再转
    const panel = JSON.parse(json).body.elements.find((e: { tag: string }) => e.tag === 'collapsible_panel');
    expect(JSON.stringify(panel.header)).not.toContain('loading_outlined');
    expect(panel.header.title.content).toContain('✅');
  });

  it('spins on the footer while thinking, before any tool starts', () => {
    const json = card([]);
    // 页脚是一个带旋转图标的按钮：图标必须挂在按钮上，markdown 元素的 icon 字段飞书不认
    const footer = JSON.parse(json).body.elements.find(
      (e: { tag: string; icon?: { token?: string } }) => e.tag === 'button' && e.icon?.token === 'loading_outlined',
    );
    expect(footer.text.content).toBe('正在思考');
    expect(footer.behaviors).toBeUndefined();
  });
});

describe('tool calls read as actions, not raw commands', () => {
  it('says what it is doing instead of the tool name and the whole command', () => {
    const json = card([running('Bash', { command: 'cd /repo && git status --short', description: '看工作区状态' })]);
    expect(json).toContain('看工作区状态');
    expect(json).not.toContain('**Bash**');
    // 原始命令不进标题，仍在面板正文里
    expect(json).toContain('git status --short');
  });

  it('names the file for read, edit and write', () => {
    expect(toolHeaderText({ id: 'a', name: 'Read', input: { file_path: '/repo/src/card/run-renderer.ts' }, status: 'running' }))
      .toContain('读 run-renderer.ts');
    expect(toolHeaderText({ id: 'a', name: 'Edit', input: { file_path: '/repo/src/a.ts' }, status: 'done' }))
      .toContain('改 a.ts');
    expect(toolHeaderText({ id: 'a', name: 'Write', input: { file_path: '/repo/src/b.ts' }, status: 'done' }))
      .toContain('写 b.ts');
  });

  it('reads a codex command_execution as a shell action', () => {
    expect(toolHeaderText({ id: 'a', name: 'command_execution', input: { command: 'git status' }, status: 'running' }))
      .toContain('运行 git');
  });

  it('names the program, not the quoted assignment, in a command', () => {
    expect(toolHeaderText({ id: 'a', name: 'Bash', input: { command: 'FOO="a b" cmd --flag' }, status: 'running' }))
      .toContain('运行 cmd');
  });

  it('names the action for search, web and subagents', () => {
    expect(toolHeaderText({ id: 'a', name: 'Grep', input: { pattern: 'streaming_mode' }, status: 'running' })).toContain('搜索');
    expect(toolHeaderText({ id: 'a', name: 'WebSearch', input: { query: 'feishu card loading icon' }, status: 'done' }))
      .toContain('上网搜');
    expect(toolHeaderText({ id: 'a', name: 'WebFetch', input: { url: 'https://open.feishu.cn/document/x' }, status: 'done' }))
      .toContain('open.feishu.cn');
    expect(toolHeaderText({ id: 'a', name: 'Agent', input: { description: '审查改动' }, status: 'running' }))
      .toContain('审查改动');
  });

  it('keeps the same wording in the markdown fallback', () => {
    const text = renderText(stateFrom([running('Read', { file_path: '/repo/src/a.ts' })]));
    expect(text).toContain('读 a.ts');
    expect(text).not.toContain('**Read**');
  });

  it('says what is happening right now in the footer', () => {
    const json = card([running('Read', { file_path: '/repo/src/a.ts' })]);
    const body = json.split('"body"')[1];
    expect(body).toContain('读 a.ts');
    expect(body).not.toContain('正在调用工具');
  });
});

describe('each kind of step has its own icon', () => {
  function donePanel(name: string, input: Record<string, unknown>): { header: { icon: { token: string } } } {
    const json = card([
      { type: 'tool_use', id: 't1', name, input },
      { type: 'tool_result', id: 't1', output: 'ok', isError: false },
    ]);
    return JSON.parse(json).body.elements.find((e: { tag: string }) => e.tag === 'collapsible_panel');
  }

  it('shows a file icon after reading and a terminal icon after a command', () => {
    expect(donePanel('Read', { file_path: '/repo/a.ts' }).header.icon.token).toBe('file_outlined');
    expect(donePanel('Bash', { command: 'ls' }).header.icon.token).toBe('terminal_outlined');
  });

  it('spins while the tool runs, then switches to its own icon', () => {
    const running = JSON.parse(card([running_tool()])).body.elements
      .find((e: { tag: string }) => e.tag === 'collapsible_panel');
    expect(running.header.icon.token).toBe('loading_outlined');
    expect(donePanel('Edit', { file_path: '/repo/a.ts' }).header.icon.token).toBe('edit_outlined');
  });

  it('uses the step icon in the footer while a tool runs, and spins while thinking', () => {
    const runningCard = JSON.parse(card([running_tool()]));
    const footer = runningCard.body.elements.find(
      (e: { tag: string; icon?: { token?: string } }) => e.tag === 'button' && e.icon,
    );
    expect(footer.icon.token).toBe('file_outlined');
    const thinking = JSON.parse(card([])).body.elements.find(
      (e: { tag: string; icon?: { token?: string } }) => e.tag === 'button' && e.icon,
    );
    expect(thinking.icon.token).toBe('loading_outlined');
  });
});

function running_tool(): AgentEvent {
  return { type: 'tool_use', id: 't1', name: 'Read', input: { file_path: '/repo/a.ts' } };
}
