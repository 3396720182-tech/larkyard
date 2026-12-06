import { describe, expect, it } from 'vitest';
import type { NormalizedMessage } from '@larksuite/channel';
import { commandClearsPending, type Controls } from '../../../src/commands/index';
import { createDefaultProfileConfig } from '../../../src/config/profile-schema';

/**
 * 平台路线图 P0-8：以前任何命令（含 /status、/help）都会清掉这个会话里还没交给 agent 的消息，
 * 用户在命令前发的追问被静默丢掉。现在只有换会话、换目录、停止当前任务的命令才清。
 */

const profileConfig = createDefaultProfileConfig({
  agentKind: 'claude',
  accounts: { app: { id: 'app-id', secret: 'secret', tenant: 'feishu' } },
  access: { admins: ['ou_admin'] },
});
const controls = {
  profile: 'claude',
  profileConfig,
  botOwnerId: 'ou_owner',
  ownerRefreshState: 'ok',
} as unknown as Controls;

function msg(content: string, senderId = 'ou_owner'): NormalizedMessage {
  return { content, senderId } as unknown as NormalizedMessage;
}

describe('commandClearsPending', () => {
  it('clears for commands that switch or stop the session', () => {
    for (const c of ['/new', '/reset', '/stop', '/cd ~/proj', '/ws use main', '/resume use abc123']) {
      expect(commandClearsPending(msg(c), controls), c).toBe(true);
    }
  });

  it('keeps the queue for read-only and listing commands', () => {
    for (const c of ['/status', '/help', '/doctor', '/ps', '/config', '/ws', '/ws list', '/resume', '/resume 10', '/cd', '/stop oc_other', '/exit p1', '/meeting status', 'hello']) {
      expect(commandClearsPending(msg(c), controls), c).toBe(false);
    }
  });

  it('keeps the queue when an admin-only switch is denied', () => {
    expect(commandClearsPending(msg('/cd ~/proj', 'ou_someone'), controls)).toBe(false);
    expect(commandClearsPending(msg('/ws use main', 'ou_someone'), controls)).toBe(false);
    expect(commandClearsPending(msg('/cd ~/proj', 'ou_admin'), controls)).toBe(true);
    expect(commandClearsPending(msg('/new', 'ou_someone'), controls)).toBe(true);
  });
});
