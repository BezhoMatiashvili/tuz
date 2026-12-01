-- Garage 1886 offers: discounts on chosen items, fixed-price bundles, and what customers are told
-- about a service (a fixed or a "from" price, how long it takes, its weekly hours, a pause).
--
-- Purely additive: the new service columns have defaults and the release before this one reads
-- and writes the same columns as before, so rolling the code back needs no down script.
--
-- * garage.discounts: one campaign takes a percent off, or sets a new price on, a list of
--   inventory items. items is [{"id", "name", "price"}]; price only for kind 'price', and for an
--   oil it is the price of one pack. The application validates the shape (automotive.offers).
-- * garage.bundles: one fixed price for a list of lines: an oil quantity (with the pack rows it
--   may be filled from), a part chosen by the customer's car (the rows it may be), a service.
-- * garage.meta_provision() is redefined whole: 0023's body plus the grants on the two tables.
--   Provisioning reruns it, so the grants hold for a role created after this migration too.

ALTER TABLE garage.services
    ADD COLUMN price_is_fixed BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN duration_minutes INTEGER
        CHECK (duration_minutes IS NULL OR duration_minutes BETWEEN 5 AND 1440),
    ADD COLUMN hours JSONB NOT NULL DEFAULT '{}'
        CHECK (jsonb_typeof(hours) = 'object' AND octet_length(hours::text) <= 1024),
    ADD COLUMN is_paused BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE garage.discounts (
    discount_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title_ka TEXT NOT NULL CHECK (char_length(title_ka) BETWEEN 1 AND 60),
    title_en TEXT NOT NULL CHECK (char_length(title_en) BETWEEN 1 AND 60),
    kind TEXT NOT NULL CHECK (kind IN ('percent', 'price')),
    percent NUMERIC(4, 1) CHECK (percent IS NULL OR (percent > 0 AND percent <= 90)),
    items JSONB NOT NULL
        CHECK (jsonb_typeof(items) = 'array' AND octet_length(items::text) <= 65536),
    starts_at TIMESTAMPTZ,
    ends_at TIMESTAMPTZ,
    is_published BOOLEAN NOT NULL DEFAULT FALSE,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((kind = 'percent') = (percent IS NOT NULL)),
    CHECK (starts_at IS NULL OR ends_at IS NULL OR ends_at > starts_at)
);
COMMENT ON TABLE garage.discounts IS 'Percent or new-price discounts on chosen inventory items.';

CREATE TABLE garage.bundles (
    bundle_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title_ka TEXT NOT NULL CHECK (char_length(title_ka) BETWEEN 1 AND 60),
    title_en TEXT NOT NULL CHECK (char_length(title_en) BETWEEN 1 AND 60),
    cars TEXT NOT NULL DEFAULT '' CHECK (char_length(cars) <= 120),
    price NUMERIC(10, 2) NOT NULL CHECK (price > 0),
    lines JSONB NOT NULL
        CHECK (jsonb_typeof(lines) = 'array' AND octet_length(lines::text) <= 65536),
    starts_at TIMESTAMPTZ,
    ends_at TIMESTAMPTZ,
    is_published BOOLEAN NOT NULL DEFAULT FALSE,
    position INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (starts_at IS NULL OR ends_at IS NULL OR ends_at > starts_at)
);
COMMENT ON TABLE garage.bundles IS 'Fixed-price bundles of an oil quantity, parts and services.';

DO $$
DECLARE
    t TEXT;
    site CONSTANT TEXT := 'EXISTS (SELECT 1 FROM pg_roles WHERE rolname=''garage_site'' '
        || 'AND pg_has_role(current_user,oid,''member''))';
    worker CONSTANT TEXT := 'EXISTS (SELECT 1 FROM pg_roles WHERE rolname=''garage_messenger'' '
        || 'AND pg_has_role(current_user,oid,''member''))';
    backup CONSTANT TEXT := 'EXISTS (SELECT 1 FROM pg_roles '
        || 'WHERE rolname=''warehouse_backup_restore_operator'' '
        || 'AND pg_has_role(current_user,oid,''member''))';
BEGIN
    FOREACH t IN ARRAY ARRAY['discounts', 'bundles']
    LOOP
        EXECUTE format('ALTER TABLE garage.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY site_access ON garage.%I FOR ALL USING (', t)
            || site || ') WITH CHECK (' || site || ')';
        EXECUTE format('CREATE POLICY worker_read ON garage.%I FOR SELECT USING (', t)
            || worker || ')';
        EXECUTE format('CREATE POLICY backup_read ON garage.%I FOR SELECT USING (', t)
            || backup || ')';
    END LOOP;
END $$;
REVOKE ALL ON garage.discounts, garage.bundles FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA garage FROM PUBLIC;

CREATE OR REPLACE FUNCTION garage.meta_provision() RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'garage_webhook') THEN
        GRANT USAGE ON SCHEMA garage TO garage_webhook;
        GRANT INSERT (event_key, field, page_id, payload) ON garage.meta_inbox TO garage_webhook;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'garage_messenger') THEN
        GRANT USAGE ON SCHEMA garage TO garage_messenger;
        GRANT SELECT, UPDATE, DELETE ON garage.meta_inbox TO garage_messenger;
        GRANT SELECT, UPDATE ON garage.meta_settings, garage.meta_page, garage.meta_tokens
            TO garage_messenger;
        GRANT SELECT, INSERT, UPDATE, DELETE ON garage.messenger_threads,
            garage.messenger_messages, garage.messenger_replies, garage.meta_comments,
            garage.meta_page_daily, garage.meta_images, garage.meta_posts,
            garage.meta_ad_accounts, garage.meta_ads, garage.meta_ad_daily,
            garage.meta_sync_runs, garage.meta_forgotten TO garage_messenger;
        GRANT SELECT, UPDATE, DELETE ON garage.meta_job_requests TO garage_messenger;
        GRANT SELECT ON garage.site_sections, garage.services TO garage_messenger;
        -- Offers (0024): the bot reads them, only the dashboard writes them.
        GRANT SELECT ON garage.discounts, garage.bundles TO garage_messenger;
        GRANT INSERT ON garage.audit_log TO garage_messenger;
        -- Alarms from the bot's turns. Only what a repeat or a phone number changes: never the chat,
        -- the kind, or who handled it (closing an alarm is the dashboard login's job).
        GRANT SELECT, INSERT, DELETE ON garage.live_alerts TO garage_messenger;
        GRANT UPDATE (reason, summary, items, occurrences, car_label, phone, phone_at,
                      updated_at, version, detail) ON garage.live_alerts TO garage_messenger;
        -- The owner's prompt edits: the bot reads them, only the dashboard writes them.
        GRANT SELECT (prompt_key, body) ON garage.llm_prompts TO garage_messenger;
        -- Clearing what the bot remembers of a tester's chat (0023).
        GRANT EXECUTE ON FUNCTION garage.messenger_clear_context(TEXT, INTEGER)
            TO garage_messenger;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA garage TO garage_messenger;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'garage_site') THEN
        GRANT SELECT, UPDATE ON garage.meta_settings TO garage_site;
        GRANT SELECT, INSERT, UPDATE, DELETE ON garage.meta_page, garage.meta_tokens TO garage_site;
        GRANT SELECT (inbox_id, field, received_at, processed_at, attempts, outcome)
            ON garage.meta_inbox TO garage_site;
        GRANT SELECT, DELETE ON garage.messenger_threads, garage.messenger_messages,
            garage.messenger_replies TO garage_site;
        GRANT UPDATE (bot_enabled, is_admin, needs_attention, attention_reason, updated_at,
                      version, waiting_dismissed_id, bot_tester)
        ON garage.messenger_threads TO garage_site;
        GRANT SELECT ON garage.meta_comments, garage.meta_page_daily, garage.meta_images,
            garage.meta_posts, garage.meta_ad_accounts, garage.meta_ads, garage.meta_ad_daily,
            garage.meta_sync_runs TO garage_site;
        GRANT UPDATE (is_hidden, public_reply_id, updated_at) ON garage.meta_comments
            TO garage_site;
        -- A customer's data deletion: their comments, and the hashed ids that keep them out.
        GRANT DELETE ON garage.meta_comments TO garage_site;
        GRANT SELECT, INSERT, UPDATE ON garage.meta_forgotten TO garage_site;
        GRANT SELECT, INSERT ON garage.meta_job_requests TO garage_site;
        -- Live chats: the dashboard marks alarms done, switches a website visitor's bot and removes a
        -- deleted customer's alarms; this login also records the website chat and raises its alarms.
        GRANT SELECT, INSERT, DELETE ON garage.live_alerts, garage.live_web_chats,
            garage.live_web_messages TO garage_site;
        GRANT UPDATE (reason, status, summary, items, occurrences, car_label, phone, phone_at,
                      updated_at, handled_by, handled_at, version, detail)
            ON garage.live_alerts TO garage_site;
        GRANT UPDATE (last_customer_at, last_bot_at, last_message_at, language, car_label,
                      bot_enabled, muted_by, muted_at, version, updated_at)
            ON garage.live_web_chats TO garage_site;
        -- Dashboard > Prompts: the owner edits the live bot's prompts and keeps their history.
        GRANT SELECT, INSERT, UPDATE, DELETE ON garage.llm_prompts TO garage_site;
        GRANT SELECT, INSERT ON garage.llm_prompt_history TO garage_site;
        -- Dashboard > Facebook > Chats, "Clear bot memory" on a tester's chat. The login cannot
        -- write engine_state itself: the function only empties it, and only for a tester.
        GRANT EXECUTE ON FUNCTION garage.messenger_clear_context(TEXT, INTEGER)
            TO garage_site;
        -- Dashboard > Offers (0024).
        GRANT SELECT, INSERT, UPDATE, DELETE ON garage.discounts, garage.bundles TO garage_site;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA garage TO garage_site;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'warehouse_backup_restore_operator') THEN
        GRANT USAGE ON SCHEMA garage TO warehouse_backup_restore_operator;
        GRANT SELECT ON ALL TABLES IN SCHEMA garage TO warehouse_backup_restore_operator;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA garage
            TO warehouse_backup_restore_operator;
    END IF;
END $$;
REVOKE ALL ON FUNCTION garage.meta_provision() FROM PUBLIC;
SELECT garage.meta_provision();
