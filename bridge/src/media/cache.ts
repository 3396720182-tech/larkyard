import { createHash } from 'node:crypto';
import { createReadStream } from 'node:fs';
import { mkdir, readdir, rename, rm, stat } from 'node:fs/promises';
import { join } from 'node:path';
import type { LarkChannel, ResourceDescriptor } from '@larksuite/channel';
import { paths } from '../config/paths';
import { readBatch } from '../core/batch';
import { log } from '../core/logger';
import {
  normalizeAttachments,
  safeExtensionForMime,
  type AttachmentCandidate,
  type UnsupportedMedia,
  type AttachmentPolicyOptions,
  type NormalizedAttachment,
} from './attachment';

export type LocalAttachment = NormalizedAttachment;

export interface MediaResolveOptions extends Partial<AttachmentPolicyOptions> {
  cacheMaxBytes?: number;
}

export interface ResourceRequest {
  messageId: string;
  resource: ResourceDescriptor;
}

export class MediaCache {
  private readonly channel: LarkChannel;
  private readonly rootDir: string;
  // Intake and the pending batch share the same descriptor objects. Cancelling
  // the batch releases them without a second queue or a cache expiry timer.
  private readonly directFiles = new WeakMap<ResourceDescriptor, AttachmentCandidate>();

  constructor(channel: LarkChannel, rootDir: string = paths.mediaDir) {
    this.channel = channel;
    this.rootDir = rootDir;
  }

  async resolve(
    items: ResourceRequest[],
    options: MediaResolveOptions = {},
    stage: 'direct' | 'batch' = 'batch',
  ): Promise<LocalAttachment[]> {
    if (items.length === 0) return [];
    const hasFiles = items.some(({ resource }) => resource.type === 'image' || resource.type === 'file');
    if (hasFiles) await mkdir(this.rootDir, { recursive: true });
    const candidates = await readBatch(items, async ({ messageId, resource }) => {
      const kind = resource.type;
      if (kind === 'sticker') {
        log.info('media', 'skip', { reason: 'sticker', fileKey: resource.fileKey });
        return;
      }
      const source = {
        source: 'lark' as const,
        sourceMessageId: messageId,
        sourceFileKey: resource.fileKey,
        ...(resource.fileName ? { originalName: resource.fileName } : {}),
      };
      if (kind === 'audio' || kind === 'video') return { ...source, kind } satisfies UnsupportedMedia;
      try {
        const prior = this.directFiles.get(resource);
        if (stage === 'batch' && prior?.sourceMessageId === messageId) {
          this.directFiles.delete(resource);
          // Cache eviction can run while the message waits behind an active turn.
          const cached = await stat(prior.absPath).catch((err: NodeJS.ErrnoException) => {
            if (err.code !== 'ENOENT') throw err;
          });
          if (cached) return prior;
        }
        const file = await this.download(messageId, resource.fileKey, kind);
        const candidate = { ...source, kind, ...file } satisfies AttachmentCandidate;
        if (stage === 'direct') this.directFiles.set(resource, candidate);
        return candidate;
      } catch (err) {
        log.fail('media', err, { fileKey: resource.fileKey });
      }
    });
    const normalized = normalizeAttachments(candidates, options);
    if (!hasFiles) return normalized;

    // Different message resources can share one content-hash path.
    const accepted = new Set<string>();
    const rejected = new Set<string>();
    for (const attachment of normalized) {
      if (attachment.absPath === undefined) continue;
      (attachment.decision === 'accepted' ? accepted : rejected).add(attachment.absPath);
    }
    for (const path of accepted) rejected.delete(path);
    await Promise.all([...rejected].map((path) => rm(path, { force: true })));
    if (typeof options.cacheMaxBytes === 'number') {
      await enforceCacheMaxBytes(this.rootDir, options.cacheMaxBytes, accepted);
    }
    return normalized;
  }

  private async download(messageId: string, fileKey: string, kind: 'image' | 'file') {
    const tmpPath = join(
      this.rootDir,
      `.tmp-${process.pid}-${Date.now()}-${Math.random().toString(36).slice(2)}`,
    );

    // Stream to disk: size limits apply after download.
    const { contentType } = await this.channel.downloadResourceToFile(messageId, fileKey, kind, tmpPath);
    const tmpStat = await stat(tmpPath);
    const hash = await hashFile(tmpPath);
    const mime = contentType ?? (kind === 'image' ? 'image/png' : 'application/octet-stream');
    const ext = safeExtensionForMime(mime);
    const absPath = join(this.rootDir, `${hash}.${ext}`);
    try {
      await stat(absPath);
      await rm(tmpPath, { force: true });
      log.info('media', 'cache-hit', { path: absPath });
    } catch {
      await rename(tmpPath, absPath);
    }
    log.info('media', 'downloaded', { path: absPath, size: tmpStat.size });
    return { absPath, size: tmpStat.size, mime, hash };
  }
}

/** Delete files under the media cache whose mtime is older than maxAgeMs. */
export async function gcMediaCache(
  maxAgeMs: number,
  root: string = paths.mediaDir,
): Promise<void> {
  try {
    await stat(root);
  } catch {
    return;
  }
  const cutoff = Date.now() - maxAgeMs;
  let removed = 0;
  const files = await listFiles(root);
  for (const p of files) {
    try {
      const st = await stat(p);
      if (st.isFile() && st.mtimeMs < cutoff) {
        await rm(p);
        removed++;
      }
    } catch {
      /* skip */
    }
  }
  if (removed > 0) log.info('media', 'gc', { removed });
}

async function listFiles(root: string): Promise<string[]> {
  const out: string[] = [];
  const entries = await readdir(root, { withFileTypes: true }).catch(() => []);
  for (const entry of entries) {
    const full = join(root, entry.name);
    if (entry.isDirectory()) {
      out.push(...await listFiles(full));
    } else if (entry.isFile()) {
      out.push(full);
    }
  }
  return out;
}

async function hashFile(path: string): Promise<string> {
  const hash = createHash('sha256');
  for await (const chunk of createReadStream(path)) {
    hash.update(chunk);
  }
  return hash.digest('hex');
}

async function enforceCacheMaxBytes(
  root: string,
  maxBytes: number,
  protectedPaths: ReadonlySet<string>,
): Promise<void> {
  if (!Number.isFinite(maxBytes) || maxBytes <= 0) return;
  const files = await Promise.all(
    (await listFiles(root)).map(async (path) => {
      const fileStat = await stat(path);
      return { path, size: fileStat.size, mtimeMs: fileStat.mtimeMs };
    }),
  );
  let total = files.reduce((sum, file) => sum + file.size, 0);
  for (const file of files
    .filter((item) => !protectedPaths.has(item.path))
    .sort((a, b) => a.mtimeMs - b.mtimeMs)) {
    if (total <= maxBytes) break;
    await rm(file.path, { force: true });
    total -= file.size;
  }
}
