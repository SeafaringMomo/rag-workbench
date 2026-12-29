# Vendored tiktoken encodings

LightRAG's `TiktokenTokenizer` (which `rag_core/chunkers/token.py` uses for the
token chunker) loads a BPE file from `openaipublic.blob.core.windows.net` the first
time it is built. On a machine without egress to that host, chunking fails with
`NameResolutionError` — the tests hang for minutes instead of failing fast.

The two files here are that download, checked in so a copy of this repository
works offline. `rag_core/chunkers/token.py:use_vendored_tokenizer_cache()` points
`TIKTOKEN_CACHE_DIR` here when nothing else is configured.

## Why the filenames look like hashes

tiktoken names each cache entry **sha1 of the download URL**, not the upstream
filename. Renaming them to `o200k_base.tiktoken` would make tiktoken miss the
cache and go to the network.

| File | Upstream URL | Needed for |
|---|---|---|
| `fb374d419588a4632f3f557e76b4b70aebbca790` | `…/encodings/o200k_base.tiktoken` | the token chunker (`gpt-4o-mini` → `o200k_base`) |
| `9b5ad71b2ce5302211f9c61530b329a4922fc6a4` | `…/encodings/cl100k_base.tiktoken` | LightRAG's embedding-token fallback |

Verify an updated copy with:

```bash
sha256sum rag_core/vendor/tiktoken/*
# fb374d… 446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d
# 9b5ad7… 223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7
```

The hashes are the ones `tiktoken_ext/openai_public.py` declares; tiktoken
itself verifies them on load, so a corrupted file fails loudly rather than
silently mis-tokenising.

## Precedence

An explicit `TIKTOKEN_CACHE_DIR` or `DATA_GYM_CACHE_DIR` wins over this
directory. LightRAG's own `~/.tiktoken_cache` adoption only applies when nothing
is configured, so it also loses — set that variable if you would rather serve
encodings from a shared location.

## Updating

Re-download both URLs, keep the sha1 filenames, and check the hashes above. The
files are content-addressed by tiktoken, so a newer upstream file with the same
URL hash but different content is a different encoding version — verify before
replacing.
