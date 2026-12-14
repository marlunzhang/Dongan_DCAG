CREATE TABLE systems (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0),
    business_line TEXT,
    mlps_level TEXT,
    deploy_mode TEXT,
    network_zone TEXT,
    vendor TEXT,
    owner_dept TEXT,
    owner_person TEXT,
    notes TEXT,
    default_mgmt_attrs_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE data_sources (
    id TEXT PRIMARY KEY NOT NULL,
    system_id TEXT NOT NULL REFERENCES systems(id),
    source_type TEXT NOT NULL CHECK (source_type IN ('mysql', 'postgres', 'oracle', 'sqlserver', 'dm', 'kingbase', 'ddl', 'excel', 'csv', 'manual')),
    display_target TEXT,
    sampling_enabled INTEGER NOT NULL DEFAULT 0 CHECK (sampling_enabled IN (0, 1)),
    scanned_at TEXT,
    summary_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (id, system_id)
);

CREATE TABLE assets_tables (
    table_uid TEXT PRIMARY KEY NOT NULL,
    system_id TEXT NOT NULL REFERENCES systems(id),
    source_id TEXT,
    asset_kind TEXT NOT NULL DEFAULT 'table' CHECK (asset_kind IN ('table', 'view', 'file', 'api', 'derived')),
    schema_name TEXT,
    table_name TEXT NOT NULL CHECK (length(trim(table_name)) > 0),
    table_comment TEXT,
    asset_desc TEXT,
    row_count_est INTEGER CHECK (row_count_est >= 0),
    update_freq TEXT,
    retention_period TEXT,
    storage_location TEXT,
    dict_diff_status TEXT CHECK (dict_diff_status IS NULL OR dict_diff_status IN ('matched', 'dict_only', 'db_only', 'mismatch')),
    excluded INTEGER NOT NULL DEFAULT 0 CHECK (excluded IN (0, 1)),
    exclude_reason TEXT,
    cat_l1 TEXT,
    cat_l2 TEXT,
    cat_l3 TEXT,
    cat_l4 TEXT,
    cat_code TEXT,
    involved_cat_codes TEXT NOT NULL DEFAULT '[]',
    is_pi INTEGER NOT NULL DEFAULT 0 CHECK (is_pi IN (0, 1)),
    is_sensitive_pi INTEGER NOT NULL DEFAULT 0 CHECK (is_sensitive_pi IN (0, 1)),
    is_public_data INTEGER NOT NULL DEFAULT 0 CHECK (is_public_data IN (0, 1)),
    share_attr TEXT,
    open_attr TEXT,
    judge_source TEXT CHECK (judge_source IN ('rule', 'sample', 'llm', 'manual', 'excel_import')),
    confidence REAL CHECK (confidence IS NULL OR confidence BETWEEN 0.0 AND 1.0),
    rationale TEXT,
    locked_by_human INTEGER NOT NULL DEFAULT 0 CHECK (locked_by_human IN (0, 1)),
    auto_industry_level TEXT,
    auto_gb_level TEXT CHECK (auto_gb_level IN ('core', 'important', 'general')),
    override_industry_level TEXT,
    override_gb_level TEXT CHECK (override_gb_level IN ('core', 'important', 'general')),
    override_reason TEXT,
    is_derived INTEGER NOT NULL DEFAULT 0 CHECK (is_derived IN (0, 1)),
    derived_type TEXT CHECK (derived_type IS NULL OR derived_type IN ('raw', 'masked', 'tagged', 'stat', 'fused')),
    review_status TEXT NOT NULL DEFAULT 'pending' CHECK (review_status IN ('pending', 'confirmed', 'flagged', 'overridden')),
    mgmt_attrs_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (table_uid, system_id),
    FOREIGN KEY (source_id, system_id) REFERENCES data_sources(id, system_id)
);

CREATE TABLE assets_fields (
    field_uid TEXT PRIMARY KEY NOT NULL,
    table_uid TEXT NOT NULL,
    system_id TEXT NOT NULL REFERENCES systems(id),
    column_name TEXT NOT NULL CHECK (length(trim(column_name)) > 0),
    column_comment TEXT,
    data_type TEXT,
    is_pk INTEGER NOT NULL DEFAULT 0 CHECK (is_pk IN (0, 1)),
    nullable INTEGER CHECK (nullable IS NULL OR nullable IN (0, 1)),
    sample_pattern_tags TEXT NOT NULL DEFAULT '[]',
    dict_diff_status TEXT CHECK (dict_diff_status IS NULL OR dict_diff_status IN ('matched', 'dict_only', 'db_only', 'mismatch')),
    dict_comment TEXT,
    db_comment TEXT,
    dict_data_type TEXT,
    db_data_type TEXT,
    excluded INTEGER NOT NULL DEFAULT 0 CHECK (excluded IN (0, 1)),
    exclude_reason TEXT,
    cat_l1 TEXT,
    cat_l2 TEXT,
    cat_l3 TEXT,
    cat_l4 TEXT,
    cat_code TEXT,
    data_subject TEXT,
    is_pi INTEGER NOT NULL DEFAULT 0 CHECK (is_pi IN (0, 1)),
    is_sensitive_pi INTEGER NOT NULL DEFAULT 0 CHECK (is_sensitive_pi IN (0, 1)),
    is_public_data INTEGER NOT NULL DEFAULT 0 CHECK (is_public_data IN (0, 1)),
    share_attr TEXT,
    open_attr TEXT,
    industry_level TEXT,
    gb_level TEXT CHECK (gb_level IS NULL OR gb_level IN ('core', 'important', 'general')),
    gb_sub_level TEXT,
    impact_objects TEXT,
    impact_degree TEXT,
    grading_factors TEXT,
    judge_source TEXT CHECK (judge_source IS NULL OR judge_source IN ('rule', 'sample', 'llm', 'manual', 'excel_import')),
    confidence REAL CHECK (confidence IS NULL OR confidence BETWEEN 0.0 AND 1.0),
    rationale TEXT,
    review_status TEXT NOT NULL DEFAULT 'pending' CHECK (review_status IN ('pending', 'confirmed', 'flagged', 'overridden')),
    locked_by_human INTEGER NOT NULL DEFAULT 0 CHECK (locked_by_human IN (0, 1)),
    reviewer TEXT,
    reviewed_at TEXT,
    remarks TEXT,
    FOREIGN KEY (table_uid, system_id) REFERENCES assets_tables(table_uid, system_id)
);

CREATE TABLE important_data_candidates (
    id TEXT PRIMARY KEY NOT NULL,
    system_id TEXT NOT NULL REFERENCES systems(id),
    scope_type TEXT NOT NULL CHECK (scope_type IN ('table', 'field_group', 'system_dataset')),
    ref_uids TEXT NOT NULL DEFAULT '[]',
    data_name TEXT,
    trigger_source TEXT CHECK (trigger_source IN ('appendix_g', 'industry_rule', 'scale_threshold', 'manual')),
    matched_clauses TEXT NOT NULL DEFAULT '[]',
    scale_desc TEXT,
    precision_desc TEXT,
    depth_desc TEXT,
    impact_analysis TEXT,
    suggested_level TEXT CHECK (suggested_level IS NULL OR suggested_level IN ('important', 'core')),
    conclusion TEXT NOT NULL DEFAULT 'pending' CHECK (conclusion IN ('pending', 'confirmed_important', 'confirmed_core', 'excluded')),
    conclusion_reason TEXT,
    reviewer TEXT,
    reviewed_at TEXT
);

CREATE TABLE import_merge_logs (
    id TEXT PRIMARY KEY NOT NULL,
    op_type TEXT NOT NULL CHECK (op_type IN ('excel_roundtrip', 'dcpack_merge')),
    source_file TEXT,
    rule_pack_hash TEXT,
    added_count INTEGER NOT NULL DEFAULT 0 CHECK (added_count >= 0),
    updated_count INTEGER NOT NULL DEFAULT 0 CHECK (updated_count >= 0),
    conflict_count INTEGER NOT NULL DEFAULT 0 CHECK (conflict_count >= 0),
    applied_at TEXT,
    operator TEXT
);

CREATE INDEX idx_data_sources_system_id ON data_sources(system_id);
CREATE INDEX idx_assets_tables_system_id ON assets_tables(system_id);
CREATE INDEX idx_assets_tables_excluded ON assets_tables(excluded);
CREATE INDEX idx_assets_fields_table_uid ON assets_fields(table_uid);
CREATE INDEX idx_assets_fields_system_id ON assets_fields(system_id);
CREATE INDEX idx_assets_fields_excluded ON assets_fields(excluded);
CREATE INDEX idx_candidates_system_id ON important_data_candidates(system_id);
