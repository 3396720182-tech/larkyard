import { randomBytes } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { log } from '../core/logger';
import { writeFileAtomic } from '../platform/atomic-write';

/**
 * 卡片回调签名用的密钥（平台路线图 P0-4）：bridge 第一次启动时生成 32 字节随机数，
 * 存在 profile 目录的 `callback-key`（0600），以后一直用它。
 *
 * 以前签名用的是飞书应用密钥，可 agent 的 lark-cli 配置里就有应用密钥，
 * 拿到它就能给自己发的卡片按钮伪造签名。这把密钥只有 bridge 用，不进 lark-cli 配置、
 * 不进 agent 的环境变量。
 *
 * 版本号从 2 开始：1 是原来的应用密钥，不再接受。
 */
export const CALLBACK_KEY_VERSION = 2;
const KEY_BYTES = 32;

export async function loadOrCreateCallbackKey(path: string): Promise<string> {
  try {
    const existing = (await readFile(path, 'utf8')).trim();
    if (/^[A-Za-z0-9_-]{43,}$/.test(existing)) return existing;
    log.warn('callback-key', 'invalid-regenerate', { path });
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== 'ENOENT') throw err;
  }
  const key = randomBytes(KEY_BYTES).toString('base64url');
  await writeFileAtomic(path, `${key}\n`, { mode: 0o600 });
  return key;
}
