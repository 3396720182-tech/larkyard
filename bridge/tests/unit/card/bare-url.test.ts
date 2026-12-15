import { describe, expect, it } from 'vitest';
import { protectBareUrls } from '../../../src/card/run-renderer.js';

describe('bare URL protection for card markdown', () => {
  it('wraps a bare URL in a code span so the client cannot rewrite it', () => {
    const url = 'https://accounts.example.com/oauth/v1/device/verify?flow_id=abc&user_code=XYZ';
    expect(protectBareUrls(`open ${url} now`)).toBe('open `' + url + '` now');
  });

  it('keeps trailing punctuation outside the code span', () => {
    expect(protectBareUrls('see https://example.com/a.')).toBe('see `https://example.com/a`.');
  });

  it('leaves markdown links and existing code spans untouched', () => {
    const linked = 'doc: [guide](https://example.com/guide?x=1)';
    const coded = 'run `https://example.com/raw` as-is';
    const fenced = '```\nhttps://example.com/block\n```';
    expect(protectBareUrls(linked)).toBe(linked);
    expect(protectBareUrls(coded)).toBe(coded);
    expect(protectBareUrls(fenced)).toBe(fenced);
  });

  it('protects several URLs in one message', () => {
    const text = 'a https://a.example/x?q=1 and https://b.example/y';
    expect(protectBareUrls(text)).toBe('a `https://a.example/x?q=1` and `https://b.example/y`');
  });
});
