-- Better clustering (COLOR_FONT_TOOLS.md Part 2, §12.3). Embeddings of any width, so CLIP_MODEL can
-- name a 768-d model (SigLIP2, ViT-L/14) without another migration: vectors carry `model_version`
-- and the worker only compares vectors of one version, embedding the rest again. Plus an optional
-- DINOv2 structure embedding (STRUCTURE_MODEL) with its own version. No vector index uses these
-- columns (clustering reads a board's vectors and compares them in the worker).

alter table public.embeddings
  alter column image_embedding type extensions.vector using image_embedding::extensions.vector,
  alter column text_embedding  type extensions.vector using text_embedding::extensions.vector,
  add column if not exists structure_embedding extensions.vector,
  add column if not exists structure_version   text;
