-- 0.87 fits the 8-bit embedding model: it accepts "What are the steps to reset my password?" for
-- "How do I reset my password?" (0.93). The word checks in tomato/gateway/cache.py reject near
-- misses that score higher still, such as swapped currencies.
ALTER TABLE teams ALTER COLUMN cache_threshold SET DEFAULT 0.87;

-- Vectors are 1.5 kB and always read, so they stay in the row instead of being moved out of it.
ALTER TABLE semantic_cache ALTER COLUMN embedding SET STORAGE PLAIN;
CREATE INDEX semantic_cache_recent ON semantic_cache (team_id, context_key, created_at DESC);
DROP INDEX semantic_cache_lookup;
