-- ArkTS Wiki 知识层模式（SRS §9.1 / ARCHITECTURE.md §7）。
--
-- 一次建齐全部表，M0 未使用的保持空表（ADR-005）：空表几乎没有成本，
-- 而后续补建会引入一次真实的数据迁移。
--
-- 约定：
--   * 时间一律 ISO-8601 带时区文本，且**分开记录**上游提交时间、抓取时间、
--     入库时间与人工编辑时间，不合并为单一“最后更新时间”（SRS §9.2）。
--   * 布尔用 INTEGER 0/1。
--   * 结构化附加信息用 JSON 文本，字段名以 `_json` 结尾。
--   * 外键声明出来是为了表达意图，但**不开启强制**：实体来自多个快照，
--     强制外键会要求全局严格的写入顺序，与增量装配模型冲突；
--     引用完整性改由 `KnowledgeStore.check_integrity()` 在发布前显式校验。

PRAGMA journal_mode=WAL;

CREATE TABLE schema_meta(
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- ===================== 来源与同步 =====================

CREATE TABLE repositories(
  repo_path            TEXT PRIMARY KEY,
  remote               TEXT,
  platform             TEXT,
  source_type          TEXT,
  allowed_refs_json    TEXT,
  authority_level      TEXT,
  license_spdx         TEXT,
  license_status       TEXT,        -- approved | pending | denied（LIC-001）
  sync_policy_json     TEXT,
  sync_state           TEXT,
  last_checked_at      TEXT,
  created_at           TEXT
);

CREATE TABLE baselines(
  baseline_id          TEXT PRIMARY KEY,
  manifest_version     TEXT,
  audit_script_version TEXT,
  generated_at         TEXT,
  repo_count           INTEGER,
  file_count           INTEGER,
  total_bytes          INTEGER,
  baseline_digest      TEXT,
  manifest_path        TEXT
);

CREATE TABLE source_snapshots(
  snapshot_id                 TEXT PRIMARY KEY,
  source_id                   TEXT,
  repo_path                   TEXT REFERENCES repositories(repo_path),
  parent_snapshot_id          TEXT REFERENCES source_snapshots(snapshot_id),
  source_kind                 TEXT,      -- git | file_external；历史摄取清单可为 file
  source_commit               TEXT,
  content_digest              TEXT,
  source_commit_committed_at  TEXT,
  fetched_at                  TEXT,
  authority_level             TEXT,
  corpus_dialect              TEXT,
  lifecycle_state             TEXT,
  ingest_rules_version        TEXT,
  classification_version      TEXT,
  rules_fingerprint           TEXT,
  included_manifest_digest    TEXT,
  remote                      TEXT,
  created_at                  TEXT
);

CREATE TABLE sync_runs(
  sync_run_id       TEXT PRIMARY KEY,
  repo_path         TEXT REFERENCES repositories(repo_path),
  idempotency_key   TEXT,
  target_ref        TEXT,
  status            TEXT,
  started_at        TEXT,
  finished_at       TEXT,
  changed_files     INTEGER,
  failures_json     TEXT,
  log_path          TEXT
);
CREATE UNIQUE INDEX idx_sync_runs_idempotency ON sync_runs(idempotency_key);

CREATE TABLE file_revisions(
  file_revision_id  TEXT PRIMARY KEY,
  snapshot_id       TEXT REFERENCES source_snapshots(snapshot_id),
  repo_path         TEXT,
  file_path         TEXT,
  category          TEXT,
  ingest_role       TEXT,
  decision          TEXT,          -- included | excluded | deferred
  rule              TEXT,
  reason            TEXT,
  blob_oid          TEXT,
  size_bytes        INTEGER,
  raw_hash          TEXT,
  normalized_hash   TEXT,
  status            TEXT
);
CREATE INDEX idx_file_revisions_path ON file_revisions(repo_path, file_path);

-- ===================== 规则与合规 =====================

CREATE TABLE exclusions(
  exclusion_id   TEXT PRIMARY KEY,
  scope          TEXT,             -- repository | document
  repo_path      TEXT,
  relative_path  TEXT,
  rule           TEXT,
  reason         TEXT,
  evidence_json  TEXT,
  created_by     TEXT,
  effective_at   TEXT,
  status         TEXT,             -- active | revoked
  restorable     INTEGER DEFAULT 1
);
CREATE INDEX idx_exclusions_repo ON exclusions(repo_path, relative_path);

CREATE TABLE dedup_clusters(
  cluster_id           TEXT PRIMARY KEY,
  kind                 TEXT,       -- exact | near | translation | mirror
  primary_document_id  TEXT,
  member_count         INTEGER,
  normalized_hash      TEXT,       -- 成簇依据；缺了它就无法解释这一簇为何成立
  decided_at           TEXT
);

CREATE TABLE dedup_members(
  cluster_id   TEXT REFERENCES dedup_clusters(cluster_id),
  document_id  TEXT,
  is_primary   INTEGER,
  similarity   REAL,
  PRIMARY KEY(cluster_id, document_id)
);

-- 内容哈希相同但因证据不足未合并的文档：必须显式留痕，不能悄悄放过
CREATE TABLE dedup_not_merged(
  normalized_hash TEXT,
  document_id     TEXT,
  reason          TEXT,
  PRIMARY KEY(normalized_hash, document_id)
);

CREATE TABLE license_policies(
  policy_id       TEXT PRIMARY KEY,
  repo_path       TEXT,
  path_glob       TEXT,
  license_spdx    TEXT,
  status          TEXT,            -- approved | pending | denied
  allowed_uses_json TEXT,          -- 内网检索 / 全文展示 / AI 使用 / 公网发布（LIC-002）
  decided_by      TEXT,
  rationale       TEXT,
  effective_at    TEXT,
  superseded_by   TEXT REFERENCES license_policies(policy_id)
);

CREATE TABLE source_gaps(
  gap_id            TEXT PRIMARY KEY,
  title             TEXT,
  impact_scope      TEXT,
  user_facing_note  TEXT,
  plan              TEXT,
  status            TEXT,
  opened_at         TEXT,
  closed_at         TEXT
);

-- ===================== 知识 =====================

CREATE TABLE documents(
  document_id                TEXT PRIMARY KEY,
  revision_id                TEXT,
  snapshot_id                TEXT REFERENCES source_snapshots(snapshot_id),
  repo_path                  TEXT,
  file_path                  TEXT,
  title                      TEXT,
  language                   TEXT,
  translation_key            TEXT,
  doc_type                   TEXT,
  source_format              TEXT,
  authority_level            TEXT,
  corpus_dialect             TEXT,
  lifecycle_state            TEXT,
  version_status             TEXT,      -- explicit | source_inferred | content_inferred | unknown
  api_levels                 TEXT,
  arkts_language_version     TEXT,
  raw_hash                   TEXT,
  normalized_hash            TEXT,
  bytes                      INTEGER,
  extent                     INTEGER,
  chunk_count                INTEGER,
  snapshot_url               TEXT NOT NULL,
  upstream_url               TEXT,
  upstream_url_status        TEXT,      -- resolved | missing | pending_admin | not_applicable
  source_commit              TEXT,
  source_commit_committed_at TEXT,
  fetched_at                 TEXT,
  indexed_at                 TEXT,
  edited_at                  TEXT,
  last_checked_at            TEXT,
  license_status             TEXT,
  review_status              TEXT,
  dedup_cluster_id           TEXT,
  is_primary                 INTEGER,
  translation_of             TEXT,
  chunking_profile_version   TEXT,
  analyzer_profile_version   TEXT
);
CREATE INDEX idx_documents_hash        ON documents(normalized_hash);
CREATE INDEX idx_documents_translation ON documents(translation_key, language);
CREATE INDEX idx_documents_path        ON documents(repo_path, file_path);
CREATE INDEX idx_documents_cluster     ON documents(dedup_cluster_id);

CREATE TABLE document_revisions(
  revision_id      TEXT PRIMARY KEY,
  document_id      TEXT REFERENCES documents(document_id),
  snapshot_id      TEXT,
  blob_oid         TEXT,
  raw_hash         TEXT,
  normalized_hash  TEXT,
  source_commit    TEXT,
  observed_at      TEXT,
  supersedes       TEXT REFERENCES document_revisions(revision_id)
);
CREATE INDEX idx_document_revisions_doc ON document_revisions(document_id);

CREATE TABLE sections(
  section_id    TEXT PRIMARY KEY,
  document_id   TEXT REFERENCES documents(document_id),
  revision_id   TEXT,
  heading_path  TEXT,
  title         TEXT,
  level         INTEGER,
  line_start    INTEGER,
  line_end      INTEGER,
  page_start    INTEGER,
  page_end      INTEGER
);
CREATE INDEX idx_sections_doc ON sections(document_id);

CREATE TABLE chunks(
  chunk_id                 TEXT PRIMARY KEY,
  document_id              TEXT REFERENCES documents(document_id),
  revision_id              TEXT,
  snapshot_id              TEXT,
  chunk_index              INTEGER,
  heading_path             TEXT,
  section_title            TEXT,
  text                     TEXT,
  embed_text               TEXT,
  content_hash             TEXT,
  chars                    INTEGER,
  line_start               INTEGER,
  line_end                 INTEGER,
  page_start               INTEGER,   -- 物理页（DAT-021）
  page_end                 INTEGER,
  printed_page_start       INTEGER,   -- 印刷页；与物理页可能不同
  printed_page_end         INTEGER,
  locator                  TEXT,
  printed_locator          TEXT,
  language                 TEXT,
  authority_level          TEXT,
  corpus_dialect           TEXT,
  source_format            TEXT,
  chunking_profile_version TEXT,
  analyzer_profile_version TEXT,
  snapshot_url             TEXT NOT NULL
);
CREATE INDEX idx_chunks_doc  ON chunks(document_id);
CREATE INDEX idx_chunks_hash ON chunks(content_hash);

CREATE TABLE symbols(
  symbol_id               TEXT PRIMARY KEY,
  snapshot_id             TEXT,
  repo_path               TEXT,
  file_path               TEXT,
  kind                    TEXT,
  name                    TEXT,
  qualified_name          TEXT,
  parent_qualified_name   TEXT,
  signature               TEXT,
  description             TEXT,
  since                   TEXT,
  since_version_text      TEXT,
  since_version_scheme    TEXT,       -- api_level | semver | unparsed
  api_level               INTEGER,
  runtime_flavor          TEXT,       -- dynamic | dynamiconly | static | staticonly
  deprecated_since        TEXT,
  use_instead             TEXT,
  syscap                  TEXT,
  is_system_api           INTEGER,
  is_crossplatform        INTEGER,
  is_atomicservice        INTEGER,
  is_form                 INTEGER,
  arkts_tag               TEXT,
  arkts_language_version  TEXT,
  arkts_language_version_evidence TEXT,
  version_status          TEXT,
  extraction_mode         TEXT,       -- declaration | tolerant_ast | tolerant_ast_clean | pattern
  symbol_confidence       REAL,
  authority_level         TEXT,
  corpus_dialect          TEXT,
  line_start              INTEGER,
  line_end                INTEGER,
  snapshot_url            TEXT NOT NULL,
  upstream_url            TEXT
);
CREATE INDEX idx_symbols_name  ON symbols(name);
CREATE INDEX idx_symbols_qname ON symbols(qualified_name);
CREATE INDEX idx_symbols_file  ON symbols(repo_path, file_path);

CREATE TABLE relations(
  relation_id  TEXT PRIMARY KEY,
  kind         TEXT,
  source       TEXT,
  target       TEXT,
  confidence   REAL,
  evidence     TEXT,
  resolution   TEXT,      -- pending | resolved | unresolved（ARCHITECTURE §3.2.3）
  occurrences  INTEGER,
  extra_json   TEXT,
  repo_path    TEXT,
  snapshot_id  TEXT
);
CREATE INDEX idx_relations_source ON relations(source);
CREATE INDEX idx_relations_target ON relations(target);
CREATE INDEX idx_relations_kind   ON relations(kind);

CREATE TABLE tombstones(
  document_id       TEXT PRIMARY KEY,
  last_revision_id  TEXT,
  repo_path         TEXT,
  file_path         TEXT,
  deleted_commit    TEXT,
  deleted_at        TEXT,
  reason            TEXT,
  superseded_by     TEXT       -- 疑似接替文档，低置信度（ADR-006）
);

CREATE TABLE manual_documents(
  manual_document_id TEXT PRIMARY KEY,
  document_id        TEXT REFERENCES documents(document_id),
  original_filename  TEXT,
  uploaded_by        TEXT,
  author             TEXT,
  authorization      TEXT,
  reviewer           TEXT,
  internal_links_json TEXT,
  revision_history_json TEXT,
  uploaded_at        TEXT,
  edited_at          TEXT
);

-- 控制面认证会话。只保存不可逆的 token 哈希；原始会话令牌只经安全 Cookie 返回。
-- 这些控制面事实不得复制进 RuntimeBundle 的正式知识投影。
CREATE TABLE auth_sessions(
  session_id       TEXT PRIMARY KEY,
  token_hash       TEXT NOT NULL UNIQUE,
  principal_id     TEXT NOT NULL,
  roles_json       TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  expires_at       TEXT NOT NULL,
  last_seen_at     TEXT NOT NULL,
  revoked_at       TEXT,
  revoked_reason   TEXT
);
CREATE INDEX idx_auth_sessions_principal ON auth_sessions(principal_id, revoked_at);
CREATE INDEX idx_auth_sessions_expiry ON auth_sessions(expires_at);

-- 人工 revision 的批准事实与异步候选发布任务。审批请求先在控制库中原子落账，
-- worker 再在隔离候选快照中构建，验证通过前不得污染在线知识视图。
CREATE TABLE publication_jobs(
  job_id                 TEXT PRIMARY KEY,
  idempotency_key        TEXT NOT NULL UNIQUE,
  manual_document_id     TEXT NOT NULL,
  document_id            TEXT NOT NULL,
  revision_id            TEXT NOT NULL,
  action                 TEXT NOT NULL,
  parent_release_id      TEXT NOT NULL,
  candidate_release_id   TEXT,
  rules_fingerprint      TEXT NOT NULL,
  requested_by           TEXT NOT NULL,
  status                 TEXT NOT NULL,
  stage                  TEXT NOT NULL,
  attempts               INTEGER NOT NULL DEFAULT 0,
  max_attempts           INTEGER NOT NULL DEFAULT 3,
  lease_owner            TEXT,
  lease_expires_at       TEXT,
  progress_json          TEXT NOT NULL DEFAULT '{}',
  error_code             TEXT,
  error_message          TEXT,
  retryable              INTEGER NOT NULL DEFAULT 0,
  knowledge_digest       TEXT,
  index_input_digest     TEXT,
  staging_path           TEXT,
  created_at             TEXT NOT NULL,
  updated_at             TEXT NOT NULL,
  started_at             TEXT,
  finished_at            TEXT,
  activated_at           TEXT
);
CREATE INDEX idx_publication_jobs_manual
  ON publication_jobs(manual_document_id, created_at);
CREATE INDEX idx_publication_jobs_claim
  ON publication_jobs(status, lease_expires_at, created_at);

CREATE TABLE manual_publications(
  manual_document_id       TEXT NOT NULL,
  revision_id              TEXT NOT NULL,
  document_id              TEXT NOT NULL,
  job_id                   TEXT NOT NULL UNIQUE,
  status                   TEXT NOT NULL,
  parent_release_id        TEXT NOT NULL,
  candidate_release_id     TEXT,
  approved_by              TEXT NOT NULL,
  approved_at              TEXT NOT NULL,
  authorization_decision   TEXT NOT NULL,
  authorization_basis      TEXT NOT NULL,
  activated_at             TEXT,
  created_at               TEXT NOT NULL,
  updated_at               TEXT NOT NULL,
  PRIMARY KEY(manual_document_id, revision_id)
);
CREATE INDEX idx_manual_publications_active
  ON manual_publications(manual_document_id, status, activated_at);

CREATE TABLE schema_migrations(
  migration_id    TEXT PRIMARY KEY,
  from_version    TEXT NOT NULL,
  to_version      TEXT NOT NULL,
  backup_path     TEXT,
  applied_at      TEXT NOT NULL
);

-- ===================== 运行与发布 =====================

CREATE TABLE ingestion_runs(
  ingestion_run_id  TEXT PRIMARY KEY,
  snapshot_id       TEXT,
  parser_versions_json TEXT,
  rules_fingerprint TEXT,
  counts_json       TEXT,
  failures_json     TEXT,
  started_at        TEXT,
  finished_at       TEXT,
  elapsed_seconds   REAL,
  log_path          TEXT
);

CREATE TABLE index_releases(
  release_id            TEXT PRIMARY KEY,
  parent_release_id     TEXT REFERENCES index_releases(release_id),
  knowledge_digest      TEXT,
  rules_fingerprint     TEXT,
  manifest_path         TEXT,
  quality_metrics_json  TEXT,
  validation_passed     INTEGER,
  is_active             INTEGER DEFAULT 0,
  built_at              TEXT,
  activated_at          TEXT,
  rolled_back_from      TEXT
);

CREATE TABLE chunking_profiles(
  profile_version   TEXT PRIMARY KEY,
  target_chars      INTEGER,
  hard_max_chars    INTEGER,
  min_chars         INTEGER,
  overlap_chars     INTEGER,
  atomic_cap_chars  INTEGER,
  embed_max_chars   INTEGER,
  atomic_rules_json TEXT,
  created_at        TEXT
);

CREATE TABLE analyzer_profiles(
  profile_version    TEXT PRIMARY KEY,
  tokenizer          TEXT,
  dictionary_version TEXT,
  normalization_json TEXT,
  embedding_model    TEXT,
  rerank_model       TEXT,
  created_at         TEXT
);

CREATE TABLE release_profiles(
  release_id                TEXT REFERENCES index_releases(release_id),
  chunking_profile_version  TEXT REFERENCES chunking_profiles(profile_version),
  analyzer_profile_version  TEXT REFERENCES analyzer_profiles(profile_version),
  PRIMARY KEY(release_id, chunking_profile_version, analyzer_profile_version)
);

-- ===================== 使用与治理 =====================

CREATE TABLE ai_drafts(
  draft_id           TEXT PRIMARY KEY,
  question           TEXT,
  evidence_json      TEXT,
  release_id         TEXT,
  model_version      TEXT,
  prompt_version     TEXT,
  output             TEXT,
  review_status      TEXT,
  source_change_state TEXT,
  created_at         TEXT,
  reviewed_at        TEXT
);

CREATE TABLE ai_sessions(
  session_id        TEXT PRIMARY KEY,
  user_id           TEXT,
  scratch_refs_json TEXT,
  budget_used_json  TEXT,
  self_check_json   TEXT,
  expires_at        TEXT,
  deleted_at        TEXT,
  created_at        TEXT
);

-- 不得保存敏感正文，因此只留查询指纹（NFR-OBS-003 / SRS §9.1）
CREATE TABLE search_queries(
  query_id         TEXT PRIMARY KEY,
  query_fingerprint TEXT,
  entry_type       TEXT,
  filters_json     TEXT,
  channels_json    TEXT,
  result_count     INTEGER,
  elapsed_ms       REAL,
  clicked_rank     INTEGER,
  release_id       TEXT,
  retention_until  TEXT,
  created_at       TEXT
);
CREATE INDEX idx_search_queries_fp ON search_queries(query_fingerprint);

CREATE TABLE feedback(
  feedback_id  TEXT PRIMARY KEY,
  query_id     TEXT REFERENCES search_queries(query_id),
  document_id  TEXT,
  chunk_id     TEXT,
  kind         TEXT,
  note         TEXT,
  status       TEXT,
  resolution   TEXT,
  created_at   TEXT,
  resolved_at  TEXT
);

CREATE TABLE audit_events(
  event_id      TEXT PRIMARY KEY,
  actor         TEXT,
  action        TEXT,
  object_type   TEXT,
  object_id     TEXT,
  before_json   TEXT,
  after_json    TEXT,
  result        TEXT,
  related_run   TEXT,
  occurred_at   TEXT
);
CREATE INDEX idx_audit_object ON audit_events(object_type, object_id);

CREATE TABLE eval_sets(
  eval_set_id     TEXT PRIMARY KEY,
  version         TEXT,
  kind            TEXT,       -- reference | scenario | …
  subset          TEXT,
  is_hidden       INTEGER DEFAULT 0,
  item_count      INTEGER,
  annotation_mode TEXT,       -- provisional_machine | human_reviewed
  created_at      TEXT
);

CREATE TABLE eval_runs(
  eval_run_id   TEXT PRIMARY KEY,
  eval_set_id   TEXT REFERENCES eval_sets(eval_set_id),
  release_id    TEXT REFERENCES index_releases(release_id),
  metrics_json  TEXT,
  evidence_path TEXT,
  annotation_mode TEXT,
  ran_at        TEXT
);

-- ===================== 检索索引（M0 后端） =====================
-- trigram 分词器对中英文都做子串匹配，代价是整句查询必须由检索层拆成
-- 多个 ≥3 字符短语后再组合，不能直接把整句交给 MATCH（SEA-015）。

CREATE VIRTUAL TABLE chunks_fts USING fts5(
  chunk_id UNINDEXED, embed_text, tokenize='trigram');

CREATE VIRTUAL TABLE symbols_fts USING fts5(
  symbol_id UNINDEXED, name, qualified_name, signature,
  tokenize='unicode61 remove_diacritics 0');
