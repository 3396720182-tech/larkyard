import type { ToolEntry } from './run-state';

const HEADER_SUMMARY_MAX = 80;
const BODY_FIELD_MAX = 600;
const OUTPUT_MAX = 1200;

/** 工具名 → 人话动词。和 ticketd 状态卡（worker.step_label）同一口径：卡片上写「在做什么」，
 * 不写工具的英文名。 */
const ACTION: Record<string, string> = {
  Read: '读',
  Edit: '改',
  MultiEdit: '改',
  Write: '写',
  NotebookEdit: '改',
  Grep: '搜索',
  Glob: '搜索',
  WebSearch: '上网搜',
  Agent: '派子代理',
  Task: '派子代理',
};

/** 文件路径只留文件名，标题里不铺整条路径。 */
function baseName(p: string): string {
  const parts = p.split('/').filter((s) => s.length > 0);
  return parts.length > 0 ? (parts[parts.length - 1] as string) : p;
}

/**
 * Cumulative cap on a tool's full body markdown (input + output + code fences
 * + headers). Even with per-field caps, pathological tools (many input
 * fields + maxed-out output) can stack to multi-KB bodies which, multiplied
 * across panels, push the card past Feishu's per-element size limit. This
 * is the last belt across the whole rendered body string.
 */
const BODY_TOTAL_MAX = 2500;

/**
 * 卡片 / markdown 模式的一行标题。
 * 过程消息（COT）走 cotBriefToolTitle，不走这里。
 * 进行中不放静态图标：卡片上由旋转的 loading 图标表示（见 run-renderer 的面板头），
 * 这里只在结束时给 ✅ / ❌；markdown 纯文本模式没有图标位，进行中仍用 ⏳。
 */
export function toolHeaderText(tool: ToolEntry): string {
  const icon = tool.status === 'done' ? '✅ ' : tool.status === 'error' ? '❌ ' : '⏳ ';
  return `${icon}${actionText(tool)}`;
}

/** 这个工具在做什么，一句话：动词 + 对象（文件名 / 搜索词 / 描述）。 */
export function actionText(tool: ToolEntry): string {
  const rec = (tool.input && typeof tool.input === 'object' ? tool.input : {}) as Record<string, unknown>;
  const str = (k: string, max = HEADER_SUMMARY_MAX): string => {
    const v = rec[k];
    if (typeof v !== 'string') return '';
    const one = v.replace(/\s+/g, ' ').trim();
    return one.length > max ? `${one.slice(0, max)}…` : one;
  };

  if (tool.name === 'Bash' || tool.name === 'command_execution') {
    return str('description') || `运行 ${programOf(str('command'))}`;
  }
  if (tool.name === 'WebFetch') {
    const host = str('url').replace(/^https?:\/\//, '').split('/')[0];
    return host ? `看网页 ${host}` : '看网页';
  }
  if (tool.name === 'WebSearch') return `上网搜 ${str('query', 40)}`.trim();
  if (tool.name === 'Agent' || tool.name === 'Task') {
    const what = str('description', 40) || str('prompt', 40);
    return what ? `派子代理：${what}` : '派子代理';
  }
  const verb = ACTION[tool.name];
  if (verb) {
    const target = tool.name === 'Grep' || tool.name === 'Glob'
      ? str('pattern', 40)
      : baseName(str('file_path') || str('notebook_path') || str('path'));
    return target ? `${verb} ${target}` : verb;
  }
  if (tool.name.startsWith('mcp__')) return `调用 ${tool.name.split('__').pop()}`;
  return `调用 ${tool.name}`;
}

/** 命令行里真正干活的程序名：跳过环境变量前缀和 cd，不带参数和路径。 */
function programOf(command: string): string {
  for (const seg of command.split(/&&|\|\||;|\|/)) {
    // 去掉成对引号里的内容再切词：FOO="a b" cmd 里的引号内容不该被当成程序名
    const words = seg.replace(/"[^"]*"|'[^']*'/g, '').trim().split(/\s+/)
      .filter((w) => w.length > 0 && !/^[A-Za-z_]\w*=/.test(w));
    const first = words.find((w) => w !== 'cd');
    if (first) return baseName(first).slice(0, 30);
  }
  return '命令';
}

export function toolBodyMd(tool: ToolEntry): string {
  const parts: string[] = [];
  const inputMd = renderInput(tool);
  if (inputMd) parts.push(inputMd);

  if (tool.output) {
    const truncated = truncate(tool.output, OUTPUT_MAX);
    if (tool.status === 'error') {
      parts.push(`\`\`\`\n${truncated}\n\`\`\``);
    } else if (tool.name === 'Bash' || tool.name === 'command_execution') {
      parts.push(renderBashOutput(truncated));
    } else {
      parts.push(`\`\`\`\n${truncated}\n\`\`\``);
    }
  } else if (tool.status === 'running') {
    parts.push('_运行中…_');
  }

  const body = parts.join('\n\n');
  if (body.length <= BODY_TOTAL_MAX) return body;
  return `${body.slice(0, BODY_TOTAL_MAX)}…\n\n_（body 已截断,完整内容查 \`/doctor\` 或日志）_`;
}

function renderInput(tool: ToolEntry): string {
  const input = tool.input;
  if (!input || typeof input !== 'object') return '';
  const rec = input as Record<string, unknown>;
  const str = (k: string): string => (typeof rec[k] === 'string' ? rec[k] as string : '');

  switch (tool.name) {
    case 'Bash':
    case 'command_execution': {
      const cmd = str('command');
      return cmd ? `\`\`\`bash\n${truncate(cmd, BODY_FIELD_MAX)}\n\`\`\`` : '';
    }
    case 'Read':
    case 'Edit':
    case 'Write':
    case 'NotebookEdit': {
      const fp = str('file_path');
      return fp ? `\`${fp}\`` : '';
    }
    case 'Grep': {
      const lines: string[] = [];
      if (str('pattern')) lines.push(`\`${str('pattern')}\``);
      if (str('path')) lines.push(`\`${str('path')}\``);
      return lines.join('\n');
    }
    case 'WebFetch':
      return str('url') ? str('url') : '';
    case 'WebSearch':
      return str('query') ? `\`${truncate(str('query'), BODY_FIELD_MAX)}\`` : '';
    default:
      return '';
  }
}

function renderBashOutput(out: string): string {
  // Some agents wrap stdout/stderr in xml-like tags; keep simple and just dump.
  return `\`\`\`\n${out}\n\`\`\``;
}

function shortenPath(p: string): string {
  return p;
}

function truncate(s: string, max: number): string {
  return s.length > max ? `${s.slice(0, max)}…` : s;
}
