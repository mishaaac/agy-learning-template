-- agy learning v2.0.0 — Relational SQLite + FTS5 Schema (ADR-034)
-- Exactly 22 logical tables: 21 normalized tables + 1 FTS5 virtual table (concepts_fts).

PRAGMA foreign_keys = ON;

-- 1. meta (singleton)
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    schema_version TEXT NOT NULL DEFAULT '2.0.0' CHECK (schema_version = '2.0.0'),
    syllabus_ordered INTEGER NOT NULL DEFAULT 0 CHECK (syllabus_ordered IN (0, 1)),
    last_ordered_at TEXT,
    current_topic_id TEXT,
    allowed_concepts_json TEXT NOT NULL DEFAULT '[]',
    forbidden_concepts_json TEXT NOT NULL DEFAULT '[]',
    recommended_next_json TEXT NOT NULL DEFAULT '{}',
    last_study_date TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 2. profile (singleton)
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    initialized INTEGER NOT NULL DEFAULT 0 CHECK (initialized IN (0, 1)),
    student_name TEXT,
    language TEXT,
    language_version TEXT,
    goal TEXT,
    context7_library_id TEXT,
    experience_level TEXT CHECK (
        experience_level IS NULL
        OR experience_level IN ('absolute_beginner', 'dev_new_language')
    ),
    pace TEXT CHECK (
        pace IS NULL
        OR pace IN ('light', 'steady', 'intensive')
    ),
    quota_mode TEXT NOT NULL DEFAULT 'eco' CHECK (quota_mode IN ('eco', 'turbo')),
    environment_json TEXT NOT NULL DEFAULT '{}',
    rpg_profile_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        initialized = 0
        OR (student_name IS NOT NULL AND length(trim(student_name)) > 0)
    )
);

-- 3. books
CREATE TABLE IF NOT EXISTS books (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    author TEXT,
    raw_dir TEXT,
    formatted_dir TEXT,
    added_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

-- 4. chapters
CREATE TABLE IF NOT EXISTS chapters (
    id TEXT PRIMARY KEY,
    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    stem TEXT NOT NULL,
    sha256 TEXT,
    needs_llm_review INTEGER NOT NULL DEFAULT 0 CHECK (needs_llm_review IN (0, 1)),
    formatted_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (book_id, relative_path)
);

-- 5. concepts
CREATE TABLE IF NOT EXISTS concepts (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    depth TEXT NOT NULL DEFAULT 'full' CHECK (depth IN ('full', 'teaser', 'overview')),
    status TEXT NOT NULL DEFAULT 'active',
    source_book_id TEXT REFERENCES books(id) ON DELETE SET NULL,
    source_refs_json TEXT NOT NULL DEFAULT '[]',
    context7_notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 6. subconcepts
CREATE TABLE IF NOT EXISTS subconcepts (
    id TEXT PRIMARY KEY,
    concept_id TEXT NOT NULL REFERENCES concepts(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    source_book_id TEXT REFERENCES books(id) ON DELETE SET NULL,
    source_ref TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0
);

-- 7. syllabus_tiers
CREATE TABLE IF NOT EXISTS syllabus_tiers (
    tier INTEGER PRIMARY KEY CHECK (tier BETWEEN 0 AND 8),
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT ''
);

-- 8. syllabus_topics
CREATE TABLE IF NOT EXISTS syllabus_topics (
    id TEXT PRIMARY KEY,
    concept_id TEXT REFERENCES concepts(id) ON DELETE SET NULL,
    tier INTEGER NOT NULL REFERENCES syllabus_tiers(tier),
    order_index INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    depth TEXT NOT NULL DEFAULT 'full' CHECK (depth IN ('full', 'teaser', 'overview')),
    status TEXT NOT NULL DEFAULT 'locked' CHECK (
        status IN (
            'locked',
            'ready',
            'in_progress',
            'provisional',
            'consolidated',
            'decaying',
            'deferred_teaser'
        )
    ),
    is_quarantined INTEGER NOT NULL DEFAULT 0 CHECK (is_quarantined IN (0, 1)),
    parent_expansion_id TEXT REFERENCES expansions(id) ON DELETE SET NULL DEFERRABLE INITIALLY DEFERRED,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 9. topic_prerequisites
CREATE TABLE IF NOT EXISTS topic_prerequisites (
    topic_id TEXT NOT NULL REFERENCES syllabus_topics(id) ON DELETE CASCADE,
    prerequisite_id TEXT NOT NULL REFERENCES syllabus_topics(id) ON DELETE CASCADE,
    PRIMARY KEY (topic_id, prerequisite_id),
    CHECK (topic_id != prerequisite_id)
);

-- 10. expansions
CREATE TABLE IF NOT EXISTS expansions (
    id TEXT PRIMARY KEY,
    parent_topic_id TEXT NOT NULL REFERENCES syllabus_topics(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    title TEXT NOT NULL,
    source_book_id TEXT REFERENCES books(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'locked' CHECK (
        status IN ('locked', 'ready', 'in_progress', 'completed')
    ),
    prerequisite_topic_ids_json TEXT NOT NULL DEFAULT '[]',
    subconcepts_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    completed_at TEXT,
    updated_at TEXT NOT NULL
);

-- 11. progress
CREATE TABLE IF NOT EXISTS progress (
    topic_id TEXT PRIMARY KEY REFERENCES syllabus_topics(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'locked' CHECK (
        status IN (
            'locked',
            'ready',
            'in_progress',
            'provisional',
            'consolidated',
            'decaying',
            'deferred_teaser'
        )
    ),
    score_percent REAL CHECK (
        score_percent IS NULL OR (score_percent >= 0.0 AND score_percent <= 100.0)
    ),
    mastery_gate_threshold REAL NOT NULL DEFAULT 0.90 CHECK (
        mastery_gate_threshold > 0.0 AND mastery_gate_threshold <= 1.0
    ),
    theory_completed INTEGER NOT NULL DEFAULT 0 CHECK (theory_completed IN (0, 1)),
    understanding_check_passed INTEGER NOT NULL DEFAULT 0 CHECK (understanding_check_passed IN (0, 1)),
    battery_complete INTEGER NOT NULL DEFAULT 0 CHECK (battery_complete IN (0, 1)),
    defense_passed INTEGER NOT NULL DEFAULT 0 CHECK (defense_passed IN (0, 1)),
    emrn_grade TEXT CHECK (emrn_grade IS NULL OR emrn_grade IN ('E', 'M', 'R', 'N')),
    last_route TEXT CHECK (
        last_route IS NULL OR last_route IN ('advance', 'spiral', 'surgical_review', 'rescue')
    ),
    attempts_count INTEGER NOT NULL DEFAULT 0 CHECK (attempts_count >= 0),
    hints_used INTEGER NOT NULL DEFAULT 0 CHECK (hints_used >= 0),
    failed_attempts INTEGER NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
    repeated_error_streak INTEGER NOT NULL DEFAULT 0 CHECK (repeated_error_streak >= 0),
    card_version INTEGER NOT NULL DEFAULT 1 CHECK (card_version >= 1),
    card_html_preserved INTEGER NOT NULL DEFAULT 1 CHECK (card_html_preserved IN (0, 1)),
    provisional_at TEXT,
    consolidated_at TEXT,
    mastery_evidence_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

-- 12. practice_missions
CREATE TABLE IF NOT EXISTS practice_missions (
    id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL REFERENCES syllabus_topics(id) ON DELETE CASCADE,
    expansion_id TEXT REFERENCES expansions(id) ON DELETE SET NULL,
    mission_type TEXT NOT NULL DEFAULT 'standard',
    title TEXT NOT NULL,
    slug TEXT NOT NULL,
    path TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    emrn_grade TEXT CHECK (emrn_grade IS NULL OR emrn_grade IN ('E', 'M', 'R', 'N')),
    score_percent REAL CHECK (
        score_percent IS NULL OR (score_percent >= 0.0 AND score_percent <= 100.0)
    ),
    attempts_count INTEGER NOT NULL DEFAULT 0 CHECK (attempts_count >= 0),
    hints_used INTEGER NOT NULL DEFAULT 0 CHECK (hints_used >= 0),
    completed_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

-- 13. fsrs_cards
CREATE TABLE IF NOT EXISTS fsrs_cards (
    topic_id TEXT PRIMARY KEY REFERENCES syllabus_topics(id) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'new' CHECK (
        state IN ('new', 'learning', 'review', 'relearning')
    ),
    stability REAL NOT NULL DEFAULT 0.0 CHECK (stability >= 0.0),
    difficulty REAL NOT NULL DEFAULT 0.0 CHECK (difficulty >= 0.0),
    elapsed_days REAL NOT NULL DEFAULT 0.0 CHECK (elapsed_days >= 0.0),
    scheduled_days REAL NOT NULL DEFAULT 0.0 CHECK (scheduled_days >= 0.0),
    reps INTEGER NOT NULL DEFAULT 0 CHECK (reps >= 0),
    lapses INTEGER NOT NULL DEFAULT 0 CHECK (lapses >= 0),
    due_at TEXT,
    last_review_at TEXT,
    implicit_credit_count INTEGER NOT NULL DEFAULT 0 CHECK (implicit_credit_count >= 0),
    card_html_preserved INTEGER NOT NULL DEFAULT 1 CHECK (card_html_preserved IN (0, 1)),
    updated_at TEXT NOT NULL
);

-- 14. fsrs_review_history
CREATE TABLE IF NOT EXISTS fsrs_review_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id TEXT NOT NULL REFERENCES syllabus_topics(id) ON DELETE CASCADE,
    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 4),
    state_before TEXT NOT NULL CHECK (
        state_before IN ('new', 'learning', 'review', 'relearning')
    ),
    state_after TEXT NOT NULL CHECK (
        state_after IN ('new', 'learning', 'review', 'relearning')
    ),
    stability REAL NOT NULL CHECK (stability >= 0.0),
    difficulty REAL NOT NULL CHECK (difficulty >= 0.0),
    elapsed_days REAL NOT NULL DEFAULT 0.0 CHECK (elapsed_days >= 0.0),
    scheduled_days REAL NOT NULL DEFAULT 0.0 CHECK (scheduled_days >= 0.0),
    review_type TEXT NOT NULL DEFAULT 'warmup',
    reviewed_at TEXT NOT NULL
);

-- 15. debts
CREATE TABLE IF NOT EXISTS debts (
    id TEXT PRIMARY KEY,
    topic_id TEXT REFERENCES syllabus_topics(id) ON DELETE SET NULL,
    concept_id TEXT REFERENCES concepts(id) ON DELETE SET NULL,
    tag TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

-- 16. bestiary
CREATE TABLE IF NOT EXISTS bestiary (
    bug_id TEXT PRIMARY KEY,
    topic_id TEXT REFERENCES syllabus_topics(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    symptom TEXT NOT NULL DEFAULT '',
    root_cause TEXT NOT NULL DEFAULT '',
    prevention_rule TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (
        status IN ('active', 'contained', 'defeated')
    ),
    occurrences INTEGER NOT NULL DEFAULT 1 CHECK (occurrences >= 0),
    last_seen_at TEXT,
    next_attack_at TEXT,
    attack_count INTEGER NOT NULL DEFAULT 0 CHECK (attack_count >= 0),
    defeated_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 17. glossary
CREATE TABLE IF NOT EXISTS glossary (
    term TEXT PRIMARY KEY,
    id TEXT UNIQUE,
    topic_id TEXT REFERENCES syllabus_topics(id) ON DELETE SET NULL,
    definition TEXT NOT NULL,
    example TEXT,
    category TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 18. boss_fights
CREATE TABLE IF NOT EXISTS boss_fights (
    id TEXT PRIMARY KEY,
    tier INTEGER NOT NULL REFERENCES syllabus_tiers(tier),
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'locked' CHECK (
        status IN ('locked', 'ready', 'in_progress', 'passed', 'failed')
    ),
    score_percent REAL CHECK (
        score_percent IS NULL OR (score_percent >= 0.0 AND score_percent <= 100.0)
    ),
    attempts_count INTEGER NOT NULL DEFAULT 0 CHECK (attempts_count >= 0),
    card_version INTEGER NOT NULL DEFAULT 1 CHECK (card_version >= 1),
    passed_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

-- 19. pause_state (singleton)
CREATE TABLE IF NOT EXISTS pause_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    is_paused INTEGER NOT NULL DEFAULT 0 CHECK (is_paused IN (0, 1)),
    paused_at TEXT,
    resumed_at TEXT,
    reason TEXT,
    reintegration_active INTEGER NOT NULL DEFAULT 0 CHECK (reintegration_active IN (0, 1)),
    reintegration_day INTEGER CHECK (
        reintegration_day IS NULL OR reintegration_day IN (1, 2, 3)
    ),
    reintegration_started_at TEXT,
    updated_at TEXT NOT NULL
);

-- 20. docs_cache
CREATE TABLE IF NOT EXISTS docs_cache (
    cache_key TEXT PRIMARY KEY,
    library_id TEXT NOT NULL,
    query TEXT NOT NULL,
    content TEXT NOT NULL,
    line_count INTEGER NOT NULL DEFAULT 0 CHECK (line_count >= 0),
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- 21. session_metrics
CREATE TABLE IF NOT EXISTS session_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    command TEXT NOT NULL CHECK (length(trim(command)) > 0),
    topic_id TEXT,
    subagent_calls INTEGER NOT NULL DEFAULT 0 CHECK (subagent_calls >= 0),
    tokens_in INTEGER NOT NULL DEFAULT 0 CHECK (tokens_in >= 0),
    tokens_out INTEGER NOT NULL DEFAULT 0 CHECK (tokens_out >= 0),
    duration_ms INTEGER NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),
    mode TEXT,
    notes_json TEXT NOT NULL DEFAULT '{}',
    recorded_at TEXT NOT NULL
);

-- 22. concepts_fts (FTS5 full-text search index)
CREATE VIRTUAL TABLE IF NOT EXISTS concepts_fts USING fts5(
    concept_id UNINDEXED,
    slug,
    title,
    description,
    subconcepts_text,
    tokenize = 'unicode61'
);

-- Indexes on foreign keys and hot query columns
CREATE INDEX IF NOT EXISTS idx_chapters_book_sha256
    ON chapters (book_id, sha256);

CREATE INDEX IF NOT EXISTS idx_concepts_source_book_id
    ON concepts (source_book_id);

CREATE INDEX IF NOT EXISTS idx_subconcepts_concept_id
    ON subconcepts (concept_id);

CREATE INDEX IF NOT EXISTS idx_subconcepts_source_book_id
    ON subconcepts (source_book_id);

CREATE INDEX IF NOT EXISTS idx_syllabus_topics_tier_order
    ON syllabus_topics (tier, order_index);

CREATE INDEX IF NOT EXISTS idx_syllabus_topics_status
    ON syllabus_topics (status);

CREATE INDEX IF NOT EXISTS idx_syllabus_topics_concept_id
    ON syllabus_topics (concept_id);

CREATE INDEX IF NOT EXISTS idx_syllabus_topics_parent_expansion_id
    ON syllabus_topics (parent_expansion_id);

CREATE INDEX IF NOT EXISTS idx_topic_prerequisites_prerequisite_id
    ON topic_prerequisites (prerequisite_id);

CREATE INDEX IF NOT EXISTS idx_expansions_parent_topic_id
    ON expansions (parent_topic_id);

CREATE INDEX IF NOT EXISTS idx_practice_missions_topic_id
    ON practice_missions (topic_id);

CREATE INDEX IF NOT EXISTS idx_practice_missions_expansion_id
    ON practice_missions (expansion_id);

CREATE INDEX IF NOT EXISTS idx_fsrs_cards_due_at
    ON fsrs_cards (due_at);

CREATE INDEX IF NOT EXISTS idx_fsrs_review_history_topic_reviewed
    ON fsrs_review_history (topic_id, reviewed_at);

CREATE INDEX IF NOT EXISTS idx_debts_status
    ON debts (status);

CREATE INDEX IF NOT EXISTS idx_debts_topic_id
    ON debts (topic_id);

CREATE INDEX IF NOT EXISTS idx_bestiary_status
    ON bestiary (status);

CREATE INDEX IF NOT EXISTS idx_bestiary_topic_id
    ON bestiary (topic_id);

CREATE INDEX IF NOT EXISTS idx_glossary_topic_id
    ON glossary (topic_id);

CREATE INDEX IF NOT EXISTS idx_boss_fights_tier
    ON boss_fights (tier);

CREATE INDEX IF NOT EXISTS idx_docs_cache_expires_at
    ON docs_cache (expires_at);

CREATE INDEX IF NOT EXISTS idx_session_metrics_command_recorded_at
    ON session_metrics (command, recorded_at);
