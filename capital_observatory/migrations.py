"""Additive schemas for local observations, routing and refresh coordination."""

SCHEMA_VERSION = 8
SCHEMA_V8 = (
    """CREATE TABLE portfolio (
        id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL CHECK(length(trim(name))>0 AND name=trim(name)),
        description TEXT NOT NULL, base_currency TEXT NOT NULL CHECK(base_currency GLOB '[A-Z][A-Z][A-Z]'),
        kind TEXT NOT NULL CHECK(kind IN ('real','virtual')),
        status TEXT NOT NULL CHECK(status IN ('active','archived')),
        horizon_date TEXT, goal TEXT NOT NULL, benchmark TEXT NOT NULL,
        notes TEXT NOT NULL, risk_level TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0))""",
    """CREATE TABLE account (
        id TEXT PRIMARY KEY NOT NULL,
        name TEXT NOT NULL CHECK(length(trim(name))>0 AND name=trim(name)),
        account_type TEXT NOT NULL CHECK(account_type IN ('broker','iis','bank','cash','virtual')),
        institution TEXT NOT NULL, description TEXT NOT NULL, notes TEXT NOT NULL,
        restrictions TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('active','archived')),
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0))""",
    """CREATE TABLE portfolio_account (
        portfolio_id TEXT NOT NULL REFERENCES portfolio(id) ON DELETE RESTRICT,
        account_id TEXT NOT NULL REFERENCES account(id) ON DELETE RESTRICT,
        created_at TEXT NOT NULL, PRIMARY KEY(portfolio_id,account_id))""",
    "CREATE INDEX portfolio_account_account ON portfolio_account(account_id,portfolio_id)",
    """CREATE TRIGGER portfolio_identity_guard BEFORE UPDATE ON portfolio
        WHEN NEW.id!=OLD.id OR NEW.kind!=OLD.kind OR NEW.base_currency!=OLD.base_currency
             OR NEW.created_at!=OLD.created_at
        BEGIN SELECT RAISE(ABORT,'immutable_portfolio_identity'); END""",
    """CREATE TRIGGER account_identity_guard BEFORE UPDATE ON account
        WHEN NEW.id!=OLD.id OR NEW.created_at!=OLD.created_at
             OR (NEW.account_type='virtual')!=(OLD.account_type='virtual')
        BEGIN SELECT RAISE(ABORT,'immutable_account_domain'); END""",
    """CREATE TRIGGER portfolio_account_insert_guard BEFORE INSERT ON portfolio_account
        WHEN (SELECT kind FROM portfolio WHERE id=NEW.portfolio_id) !=
                CASE (SELECT account_type FROM account WHERE id=NEW.account_id)
                WHEN 'virtual' THEN 'virtual' ELSE 'real' END
             OR (SELECT status FROM portfolio WHERE id=NEW.portfolio_id)!='active'
             OR (SELECT status FROM account WHERE id=NEW.account_id)!='active'
        BEGIN SELECT RAISE(ABORT,'incompatible_or_archived_link'); END""",
    """CREATE TRIGGER portfolio_account_update_guard BEFORE UPDATE ON portfolio_account
        BEGIN SELECT RAISE(ABORT,'immutable_portfolio_account_link'); END""",
)
V8_COLUMNS = {
    'portfolio': 'id name description base_currency kind status horizon_date goal benchmark notes risk_level created_at updated_at revision',
    'account': 'id name account_type institution description notes restrictions status created_at updated_at revision',
    'portfolio_account': 'portfolio_id account_id created_at',
}
V8_TRIGGERS = ('portfolio_identity_guard', 'account_identity_guard',
               'portfolio_account_insert_guard', 'portfolio_account_update_guard')
SCHEMA_V7 = (
    """CREATE TABLE history_calendar_revision (
        version INTEGER PRIMARY KEY CHECK(version>0), recorded_at TEXT NOT NULL,
        configuration_json TEXT NOT NULL)""",
    """CREATE TABLE history_range (
        run_id TEXT NOT NULL, task_key TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES data_source(id),
        calendar_version INTEGER NOT NULL REFERENCES history_calendar_revision(version),
        from_date TEXT NOT NULL, till_date TEXT NOT NULL, confirmed_through TEXT,
        mapping_json TEXT NOT NULL, adapter_version TEXT NOT NULL,
        PRIMARY KEY(run_id,task_key),
        FOREIGN KEY(run_id,task_key) REFERENCES market_result(run_id,task_key))""",
)
V7_COLUMNS = {
    "history_calendar_revision": "version recorded_at configuration_json",
    "history_range": "run_id task_key source_id calendar_version from_date till_date confirmed_through mapping_json adapter_version",
}
SCHEMA_V6 = (
    """CREATE TABLE refresh_scope_revision (
        version INTEGER PRIMARY KEY CHECK(version>0), recorded_at TEXT NOT NULL,
        requests_json TEXT NOT NULL)""",
    """CREATE TABLE source_access_revision (
        id INTEGER PRIMARY KEY, source_id TEXT NOT NULL REFERENCES data_source(id),
        dataset TEXT NOT NULL CHECK(dataset IN ('latest','daily','metadata','payments','fx')),
        adapter_version TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        evidence TEXT NOT NULL, confirmed_by TEXT NOT NULL, recorded_at TEXT NOT NULL,
        expires_at TEXT)""",
    "CREATE INDEX source_access_lookup ON source_access_revision(source_id,dataset,id)",
)
V6_COLUMNS = {
    "refresh_scope_revision": "version recorded_at requests_json",
    "source_access_revision": "id source_id dataset adapter_version enabled evidence confirmed_by recorded_at expires_at",
}
QUOTE_FIELDS = ("price", "accrued_interest", "face_value", "yield_pct", "turnover", "lot_size")
QUOTE_COLUMNS = """
    source_id TEXT NOT NULL REFERENCES data_source(id) ON DELETE RESTRICT,
    listing_id TEXT NOT NULL REFERENCES trading_listing(id) ON DELETE RESTRICT,
    field TEXT NOT NULL CHECK(field IN ('price','accrued_interest','face_value','yield_pct','turnover','lot_size')),
    value TEXT CHECK(value IS NULL OR typeof(value)='text'),
    unit TEXT NOT NULL CHECK(unit IN ('currency_per_security','percent_of_face','percent_per_year',
        'currency_amount','securities_per_lot','unknown')),
    currency TEXT,
    observed_at TEXT, market_date TEXT, retrieved_at TEXT,
    quality TEXT NOT NULL CHECK(quality IN ('verified','legacy_unverified','incomplete')),
    missing_reason TEXT CHECK(value IS NOT NULL OR missing_reason IS NOT NULL),
    raw_market_time TEXT, recorded_at TEXT NOT NULL
"""
SCHEMA_V2 = (
    """CREATE TABLE schema_migration (
        version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)""",
    """CREATE TABLE data_source (
        id TEXT PRIMARY KEY NOT NULL, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('legacy','manual','provider')),
        access_status TEXT NOT NULL CHECK(access_status IN ('unverified','local_only','disabled'))
    )""",
    f"""CREATE TABLE market_quote_latest ({QUOTE_COLUMNS},
        PRIMARY KEY(source_id, listing_id, field))""",
    f"""CREATE TABLE market_quote_daily ({QUOTE_COLUMNS},
        session_date TEXT NOT NULL,
        finality TEXT NOT NULL CHECK(finality IN ('preliminary','confirmed')),
        revision INTEGER NOT NULL CHECK(revision>0), correction_reason TEXT,
        PRIMARY KEY(source_id, listing_id, session_date, field, revision))""",
    "CREATE INDEX daily_listing_date ON market_quote_daily(listing_id,session_date)",
    """CREATE TABLE fx_rate (
        source_id TEXT NOT NULL REFERENCES data_source(id) ON DELETE RESTRICT,
        base_currency TEXT NOT NULL, quote_currency TEXT NOT NULL,
        rate_date TEXT NOT NULL, rate TEXT NOT NULL CHECK(typeof(rate)='text'),
        retrieved_at TEXT, recorded_at TEXT NOT NULL,
        quality TEXT NOT NULL CHECK(quality IN ('verified','legacy_unverified')),
        revision INTEGER NOT NULL CHECK(revision>0), correction_reason TEXT,
        CHECK(base_currency <> quote_currency),
        PRIMARY KEY(source_id,base_currency,quote_currency,rate_date,revision))""",
    """CREATE TABLE market_import (
        id TEXT PRIMARY KEY NOT NULL,
        source_id TEXT NOT NULL REFERENCES data_source(id) ON DELETE RESTRICT,
        source_sha256 TEXT NOT NULL, imported_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status='imported'), warnings_json TEXT NOT NULL,
        UNIQUE(source_id,source_sha256))""",
    """CREATE TABLE market_quote_correction (
        id TEXT PRIMARY KEY NOT NULL,
        source_id TEXT NOT NULL REFERENCES data_source(id) ON DELETE RESTRICT,
        listing_id TEXT NOT NULL REFERENCES trading_listing(id) ON DELETE RESTRICT,
        field TEXT NOT NULL, previous_json TEXT NOT NULL, replacement_json TEXT NOT NULL,
        reason TEXT NOT NULL, recorded_at TEXT NOT NULL)""",
)

V1_COLUMNS = {
    "instrument": "id name kind isin face_currency status",
    "trading_listing": "id instrument_id venue board symbol trading_currency settlement_currency lot_size",
    "external_identifier": "namespace value instrument_id source_sha256",
}
V2_COLUMNS = {
    "schema_migration": "version name applied_at",
    "data_source": "id code name kind access_status",
    "market_quote_latest": "source_id listing_id field value unit currency observed_at market_date retrieved_at quality missing_reason raw_market_time recorded_at",
    "market_quote_daily": "source_id listing_id field value unit currency observed_at market_date retrieved_at quality missing_reason raw_market_time recorded_at session_date finality revision correction_reason",
    "fx_rate": "source_id base_currency quote_currency rate_date rate retrieved_at recorded_at quality revision correction_reason",
    "market_import": "id source_id source_sha256 imported_at status warnings_json",
    "market_quote_correction": "id source_id listing_id field previous_json replacement_json reason recorded_at",
}

# Whole configuration snapshots are append-only; every route keeps its revision.
SCHEMA_V3 = (
    """CREATE TABLE source_config_revision (
        version INTEGER PRIMARY KEY CHECK(version>0), recorded_at TEXT NOT NULL)""",
    """CREATE TABLE source_mapping (
        version INTEGER NOT NULL REFERENCES source_config_revision(version),
        source_id TEXT NOT NULL REFERENCES data_source(id),
        dataset TEXT NOT NULL CHECK(dataset IN ('latest','daily','metadata','payments','fx')),
        scope TEXT NOT NULL CHECK(scope IN ('listing','instrument','fx')),
        target TEXT NOT NULL, external_id TEXT NOT NULL,
        venue TEXT NOT NULL, board TEXT NOT NULL, market TEXT NOT NULL,
        unit TEXT NOT NULL, currency TEXT NOT NULL, semantics TEXT NOT NULL,
        PRIMARY KEY(version,source_id,dataset,scope,target),
        UNIQUE(version,source_id,dataset,external_id,venue,board,market))""",
    """CREATE TABLE source_policy (
        version INTEGER NOT NULL REFERENCES source_config_revision(version),
        scope TEXT NOT NULL CHECK(scope IN ('listing','instrument','kind','fx')),
        target TEXT NOT NULL,
        dataset TEXT NOT NULL CHECK(dataset IN ('latest','daily','metadata','payments','fx')),
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        fallback_on TEXT NOT NULL CHECK(fallback_on IN ('never','temporary_unavailable')),
        PRIMARY KEY(version,scope,target,dataset))""",
    """CREATE TABLE source_policy_member (
        version INTEGER NOT NULL, scope TEXT NOT NULL, target TEXT NOT NULL, dataset TEXT NOT NULL,
        priority INTEGER NOT NULL CHECK(priority>=0),
        source_id TEXT NOT NULL REFERENCES data_source(id),
        PRIMARY KEY(version,scope,target,dataset,priority),
        UNIQUE(version,scope,target,dataset,source_id),
        FOREIGN KEY(version,scope,target,dataset)
            REFERENCES source_policy(version,scope,target,dataset))""",
)
V3_COLUMNS = {
    "source_config_revision": "version recorded_at",
    "source_mapping": "version source_id dataset scope target external_id venue board market unit currency semantics",
    "source_policy": "version scope target dataset enabled fallback_on",
    "source_policy_member": "version scope target dataset priority source_id",
}

SCHEMA_V4 = (
    """CREATE TABLE sync_run (
        id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE,
        trigger TEXT NOT NULL CHECK(trigger IN ('automatic','manual','backfill')),
        configuration_version INTEGER NOT NULL, started_at TEXT NOT NULL,
        finished_at TEXT, lease_until TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('running','success','partial','error','interrupted')))
    """,
    """CREATE TABLE sync_state (
        id INTEGER PRIMARY KEY CHECK(id=1), last_attempt_at TEXT, last_finished_at TEXT,
        last_success_at TEXT, last_status TEXT NOT NULL,
        next_auto_due_at TEXT, active_run_id TEXT REFERENCES sync_run(id),
        last_manual_at TEXT)
    """,
    "INSERT INTO sync_state VALUES (1,NULL,NULL,NULL,'never',NULL,NULL,NULL)",
    """CREATE TABLE sync_task (
        run_id TEXT NOT NULL REFERENCES sync_run(id), task_key TEXT NOT NULL,
        request_json TEXT NOT NULL, plan_json TEXT,
        status TEXT NOT NULL CHECK(status IN ('pending','updated','unchanged','error','interrupted')),
        error_code TEXT, source_id TEXT REFERENCES data_source(id),
        finished_at TEXT, observed_at TEXT,
        PRIMARY KEY(run_id,task_key))""",
    """CREATE TABLE sync_dataset_state (
        task_key TEXT PRIMARY KEY, last_attempt_at TEXT NOT NULL,
        last_success_at TEXT, observed_at TEXT, last_status TEXT NOT NULL,
        source_id TEXT REFERENCES data_source(id), error_code TEXT)""",
    """CREATE TABLE sync_provider_state (
        provider TEXT PRIMARY KEY, next_allowed_at TEXT, circuit_until TEXT,
        blocked INTEGER NOT NULL CHECK(blocked IN (0,1)),
        failures INTEGER NOT NULL CHECK(failures>=0), requests INTEGER NOT NULL CHECK(requests>=0),
        last_http_status INTEGER, updated_at TEXT NOT NULL)""",
)
V4_COLUMNS = {
    "sync_run": "id token trigger configuration_version started_at finished_at lease_until status",
    "sync_state": "id last_attempt_at last_finished_at last_success_at last_status next_auto_due_at active_run_id last_manual_at",
    "sync_task": "run_id task_key request_json plan_json status error_code source_id finished_at observed_at",
    "sync_dataset_state": "task_key last_attempt_at last_success_at observed_at last_status source_id error_code",
    "sync_provider_state": "provider next_allowed_at circuit_until blocked failures requests last_http_status updated_at",
}

# One immutable selection receipt per successful task, not a quote polling log.
SCHEMA_V5 = (
    """CREATE TABLE market_result (
        run_id TEXT NOT NULL, task_key TEXT NOT NULL,
        source_id TEXT NOT NULL REFERENCES data_source(id),
        checked_at TEXT NOT NULL, failures_json TEXT NOT NULL,
        observations_json TEXT NOT NULL, warnings_json TEXT NOT NULL,
        correction_reason TEXT,
        PRIMARY KEY(run_id,task_key),
        FOREIGN KEY(run_id,task_key) REFERENCES sync_task(run_id,task_key))""",
)
V5_COLUMNS = {
    "market_result": "run_id task_key source_id checked_at failures_json observations_json warnings_json correction_reason",
}
