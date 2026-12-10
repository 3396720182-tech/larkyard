import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { describe, expect, it } from 'vitest';

/**
 * 共享契约（仓库根目录 contracts/bridge-log.json，openspec add-shared-contracts，平台路线图 P1-1）：
 * ticketd 读的 bridge 日志事件，在 bridge 源码里真的有人发，要求的字段带着。
 * 改了这里列的事件名或字段，ticketd 判在线 / 判空闲 / 统计成本 / 认主人就会悄悄失效，所以先改契约、再改 ticketd。
 */

type Pair = [string, string];

interface Contract {
  version: number;
  online: Pair[];
  started: Pair;
  activity_phases: string[];
  noise: Pair[];
  pool: { phase: string; events: string[]; int_fields: string[] };
  fast_path: { phase: string; events: string[] };
  session_cost: { enter: Pair; usage: Pair; fields: { enter: string[]; usage: string[] } };
  owner_claim: { event: Pair; fields: string[] };
}

const root = process.cwd();
const contract: Contract = JSON.parse(readFileSync(join(root, '..', 'contracts', 'bridge-log.json'), 'utf8'));

function tsFiles(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) out.push(...tsFiles(p));
    else if (p.endsWith('.ts')) out.push(p);
  }
  return out;
}

interface Call {
  phase: string;
  event: string;
  where: string;
  args: string; // 从 phase 起到调用结束的原文（按括号配对），找字段名用
}

// log.info('phase', 'event', …) / log.warn / log.debug / log.error；只认字面量写法
const CALL_RE = /\blog\.(?:info|warn|debug|error)\(\s*'([^']+)'\s*,\s*'([^']+)'/g;

function callArgs(text: string, open: number): string {
  let depth = 0;
  for (let i = open; i < text.length; i++) {
    const c = text[i];
    if (c === '(' || c === '{' || c === '[') depth++;
    else if (c === ')' || c === '}' || c === ']') {
      depth--;
      if (depth === 0) return text.slice(open, i + 1);
    }
  }
  return text.slice(open);
}

const calls: Call[] = [];
for (const file of tsFiles(join(root, 'src'))) {
  const text = readFileSync(file, 'utf8');
  for (const m of text.matchAll(CALL_RE)) {
    const open = (m.index ?? 0) + m[0].indexOf('(');
    const line = text.slice(0, m.index).split('\n').length;
    calls.push({ phase: m[1] ?? '', event: m[2] ?? '', where: `${relative(root, file)}:${line}`, args: callArgs(text, open) });
  }
}

function emitted(phase: string, event: string): Call[] {
  return calls.filter((c) => c.phase === phase && c.event === event);
}

function hasField(c: Call, field: string): boolean {
  return new RegExp(`(?:^|[\\s{,])${field}\\s*[:,}]`).test(c.args);
}

describe('bridge log contract (contracts/bridge-log.json)', () => {
  it('has a version', () => {
    expect(Number.isInteger(contract.version)).toBe(true);
  });

  it('found log calls to check against', () => {
    expect(calls.length).toBeGreaterThan(100);
  });

  const pairs: [string, Pair][] = [
    ...contract.online.map((p): [string, Pair] => ['online', p]),
    ['started', contract.started],
    ...contract.noise.map((p): [string, Pair] => ['noise', p]),
    ...contract.pool.events.map((e): [string, Pair] => ['pool', [contract.pool.phase, e]]),
    ...contract.fast_path.events.map((e): [string, Pair] => ['fast_path', [contract.fast_path.phase, e]]),
    ['session_cost.enter', contract.session_cost.enter],
    ['session_cost.usage', contract.session_cost.usage],
    ['owner_claim', contract.owner_claim.event],
  ];

  it.each(pairs)('%s: %j is emitted somewhere in bridge/src', (_what, [phase, event]) => {
    expect(emitted(phase, event), `${phase}/${event} not found in bridge/src`).not.toHaveLength(0);
  });

  it.each(contract.activity_phases)('activity phase %s is emitted', (phase) => {
    expect(calls.some((c) => c.phase === phase), `no log call uses phase ${phase}`).toBe(true);
  });

  it('every pool event carries the int fields ticketd reads', () => {
    for (const event of contract.pool.events) {
      for (const c of emitted(contract.pool.phase, event)) {
        for (const f of contract.pool.int_fields) expect(hasField(c, f), `${c.where} misses ${f}`).toBe(true);
      }
    }
  });

  it('session cost events carry the fields ticketd reads', () => {
    const { enter, usage, fields } = contract.session_cost;
    for (const c of emitted(...enter)) for (const f of fields.enter) expect(hasField(c, f), `${c.where} misses ${f}`).toBe(true);
    for (const c of emitted(...usage)) for (const f of fields.usage) expect(hasField(c, f), `${c.where} misses ${f}`).toBe(true);
  });

  it('owner-claim event carries the fields ticketd reads', () => {
    for (const c of emitted(...contract.owner_claim.event)) {
      for (const f of contract.owner_claim.fields) expect(hasField(c, f), `${c.where} misses ${f}`).toBe(true);
    }
  });
});
