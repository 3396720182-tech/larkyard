import { readFile, readdir, rm, stat, utimes } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createHash } from 'node:crypto';
import { mkdtemp, writeFile } from 'node:fs/promises';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { gcMediaCache, MediaCache } from '../../../src/media/cache.js';
import { toPromptAttachment } from '../../../src/media/attachment.js';
import { tryDirectGen } from '../../../src/larkyard/direct-gen.js';
import type { NormalizedMessage } from '@larksuite/channel';

const cleanups: Array<() => Promise<void>> = [];

afterEach(async () => {
  await Promise.all(cleanups.splice(0).map((cleanup) => cleanup()));
});

describe('hash media attachment resolver', () => {
  it('downloads message resources into content-hash paths without original names or file keys', async () => {
    const root = await tempDir();
    const bytes = Buffer.from('image-bytes');
    const cache = new MediaCache(fakeChannel(bytes), root);

    const [attachment] = await cache.resolve([
      {
        messageId: 'om_1',
        resource: {
          type: 'image',
          fileKey: 'img_secret_key',
          fileName: 'private name.png',
        } as never,
      },
    ]);

    const hash = createHash('sha256').update(bytes).digest('hex');
    expect(attachment).toMatchObject({
      absPath: join(root, `${hash}.png`),
      path: join(root, `${hash}.png`),
      hash,
      size: bytes.length,
      mime: 'image/png',
      sourceMessageId: 'om_1',
      sourceFileKey: 'img_secret_key',
      originalName: 'private name.png',
      decision: 'accepted',
    });
    expect(attachment?.absPath).not.toContain('img_secret_key');
    expect(attachment?.absPath).not.toContain('private');
    expect(await readFile(attachment!.absPath!, 'utf8')).toBe('image-bytes');
  });

  it('hashes downloaded resources without reading the full file into memory', async () => {
    const source = await readFile(new URL('../../../src/media/cache.ts', import.meta.url), 'utf8');

    expect(source).not.toContain('readFile(tmpPath)');
    expect(source).toContain('createReadStream(path)');
  });

  it('skips audio and video before downloading, preserving order and the image quota', async () => {
    const root = await tempDir();
    const downloads: string[] = [];
    const cache = new MediaCache(fakeChannel(Buffer.from('image'), downloads), root);
    const result = await cache.resolve([
      { messageId: 'om_1', resource: { type: 'video', fileKey: 'vid_1' } },
      { messageId: 'om_2', resource: { type: 'image', fileKey: 'img_2' } },
      { messageId: 'om_3', resource: { type: 'audio', fileKey: 'aud_3' } },
    ], { maxCount: 1 });

    expect(downloads).toEqual(['img_2']);
    const prompt = result.map(toPromptAttachment);
    expect(prompt).toMatchObject([
      { kind: 'video', sourceMessageId: 'om_1', decision: 'skipped', rejectionReason: 'unsupported-kind' },
      { kind: 'image', sourceMessageId: 'om_2', decision: 'accepted' },
      { kind: 'audio', sourceMessageId: 'om_3', decision: 'skipped', rejectionReason: 'unsupported-kind' },
    ]);
    expect(prompt[0]?.path).toBeUndefined();
    expect(prompt[2]?.path).toBeUndefined();
    expect(await readFile(prompt[1]!.path!, 'utf8')).toBe('image');
  });

  it('does not open the cache for a video-only message', async () => {
    const root = join(await tempDir(), 'media');
    const cache = new MediaCache(fakeChannel(Buffer.from('video')), root);
    const result = await cache.resolve([
      { messageId: 'om_1', resource: { type: 'video', fileKey: 'vid_1' } },
    ], { cacheMaxBytes: 100 });
    expect(result[0]?.decision).toBe('skipped');
    await expect(stat(root)).rejects.toMatchObject({ code: 'ENOENT' });
  });

  it('garbage-collects old cache files by TTL', async () => {
    const root = await tempDir();
    const oldPath = join(root, 'old.bin');
    const freshPath = join(root, 'fresh.bin');
    await writeFile(oldPath, 'old');
    await writeFile(freshPath, 'fresh');
    const oldTime = new Date(Date.now() - 10_000);
    await utimes(oldPath, oldTime, oldTime);

    await gcMediaCache(1_000, root);

    const files = await readdir(root);
    expect(files).toEqual(['fresh.bin']);
    expect((await stat(freshPath)).isFile()).toBe(true);
  });

  it('enforces cacheMaxBytes without deleting files from the current resolution', async () => {
    const root = await tempDir();
    const oldPath = join(root, 'old.bin');
    await writeFile(oldPath, 'old-cache-entry');
    const oldTime = new Date(Date.now() - 10_000);
    await utimes(oldPath, oldTime, oldTime);

    const bytes = Buffer.from('fresh-image');
    const cache = new MediaCache(fakeChannel(bytes), root);
    const [attachment] = await cache.resolve(
      [
        {
          messageId: 'om_1',
          resource: { type: 'image', fileKey: 'img_secret_key' } as never,
        },
      ],
      { cacheMaxBytes: bytes.length },
    );

    await expect(stat(oldPath)).rejects.toMatchObject({ code: 'ENOENT' });
    await expect(stat(attachment!.absPath!)).resolves.toMatchObject({ size: bytes.length });
  });

  it('keeps an accepted image when a second copy exceeds the batch limit', async () => {
    const root = await tempDir();
    const bytes = Buffer.from('same-image');
    const cache = new MediaCache(fakeChannel(bytes), root);
    const [first, second] = await cache.resolve([
      { messageId: 'om_1', resource: { type: 'image', fileKey: 'img_1' } },
      { messageId: 'om_2', resource: { type: 'image', fileKey: 'img_2' } },
    ], { maxCount: 1, cacheMaxBytes: bytes.length });

    expect(first?.decision).toBe('accepted');
    expect(second).toMatchObject({
      decision: 'rejected', rejectionReason: 'too-many-attachments', absPath: first!.absPath!,
    });
    expect(await readFile(first!.absPath!)).toEqual(bytes);
  });

  it('removes current files that attachment policy rejects', async () => {
    const root = await tempDir();
    const bytes = Buffer.from('oversized-image');
    const cache = new MediaCache(fakeChannel(bytes), root);

    const [attachment] = await cache.resolve(
      [
        {
          messageId: 'om_1',
          resource: { type: 'image', fileKey: 'img_secret_key' } as never,
        },
      ],
      { imageMaxBytes: bytes.length - 1, cacheMaxBytes: bytes.length - 1 },
    );

    expect(attachment).toMatchObject({
      decision: 'rejected',
      rejectionReason: 'image-too-large',
    });
    await expect(stat(attachment!.absPath!)).rejects.toMatchObject({ code: 'ENOENT' });
  });

  it('downloads two at a time and applies limits in arrival order even if a download fails', async () => {
    const root = await tempDir();
    let active = 0;
    let peak = 0;
    let unblock!: () => void;
    const first = new Promise<void>((resolve) => { unblock = resolve; });
    const cache = new MediaCache({
      async downloadResourceToFile(_id: string, key: string, _type: string, path: string) {
        peak = Math.max(peak, ++active);
        try {
          if (key === 'img_1') await first;
          await Promise.resolve();
          if (key === 'img_2') throw new Error('unavailable');
          await writeFile(path, key);
          return { contentType: 'image/png', bytesWritten: key.length };
        } finally {
          active--;
        }
      },
    } as never, root);
    const pending = cache.resolve(['img_1', 'img_2', 'img_3'].map((fileKey) => ({
      messageId: 'om_1', resource: { type: 'image', fileKey },
    })), { maxCount: 1 });
    try {
      await vi.waitFor(() => expect(peak).toBe(2));
    } finally {
      unblock();
    }
    const result = await pending;
    expect(result.map((a) => [a.sourceFileKey, a.decision])).toEqual([
      ['img_1', 'accepted'], ['img_3', 'rejected'],
    ]);
    expect(await readFile(result[0]!.absPath!, 'utf8')).toBe('img_1');
  });
});

describe('direct generation handing a reference image back to the main session', () => {
  async function declined() {
    const downloads: string[] = [];
    const media = new MediaCache(fakeChannel(Buffer.from('reference'), downloads), await tempDir());
    const resource = { type: 'image', fileKey: 'img_ref' } as const;
    const msg = { messageId: 'om_ref', chatId: 'oc_1', senderId: 'ou_owner',
      content: '/图 改成横版', resources: [resource] } as unknown as NormalizedMessage;
    const run = vi.fn(async (_args: string[]) => ({ code: 1, stdout: '', stderr: '' }));
    expect(await tryDirectGen({ msg, media, bin: 'ticket', run })).toBe(false);
    const args = run.mock.calls[0]![0];
    expect(args.at(-2)).toBe('--resource');
    return { media, downloads, path: args.at(-1)!, item: { messageId: msg.messageId, resource } };
  }

  it('hands the original file to the pending batch once', async () => {
    const { media, downloads, item, path } = await declined();
    const [file] = await media.resolve([item]);
    expect(file).toMatchObject({ decision: 'accepted', absPath: path });
    expect(downloads).toEqual(['img_ref']);
    await media.resolve([item]);
    expect(downloads).toHaveLength(2);
  });

  it('reuses the same download but reapplies the combined batch limit', async () => {
    const { media, downloads, item, path } = await declined();
    const batch = await media.resolve([
      { messageId: 'om_earlier', resource: { type: 'image', fileKey: 'img_first' } }, item,
    ], { maxCount: 1 });
    expect(downloads).toEqual(['img_ref', 'img_first']);
    expect(batch[0]?.decision).toBe('accepted');
    expect(batch[1]).toMatchObject({ decision: 'rejected', rejectionReason: 'too-many-attachments' });
    expect(await readFile(path, 'utf8')).toBe('reference');
  });

  it('fetches an evicted file again and never shares a download across messages', async () => {
    const { media, downloads, item, path } = await declined();
    await media.resolve([{ ...item, messageId: 'om_other' }]);
    expect(downloads).toHaveLength(2);
    await rm(path);
    const [file] = await media.resolve([item]);
    expect(downloads).toHaveLength(3);
    expect(file?.decision).toBe('accepted');
    expect(await readFile(path, 'utf8')).toBe('reference');
  });
});

function fakeChannel(bytes: Buffer, downloads: string[] = []) {
  return {
    async downloadResourceToFile(
      _messageId: string,
      fileKey: string,
      _type: string,
      destPath: string,
    ) {
      downloads.push(fileKey);
      await writeFile(destPath, bytes);
      return { contentType: 'image/png', bytesWritten: bytes.length };
    },
  } as never;
}

async function tempDir(): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), 'attachment-resolver-test-'));
  cleanups.push(() => rm(dir, { recursive: true, force: true }));
  return dir;
}
