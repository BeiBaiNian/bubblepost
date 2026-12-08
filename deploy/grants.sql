-- Run in psql as the role that owns and upgrades bubblepost_v1.
-- Pass the existing application login with -v app_role=...
-- The database owner controls CONNECT separately.
\set ON_ERROR_STOP on
BEGIN;
GRANT USAGE ON SCHEMA bubblepost_v1 TO :"app_role";

GRANT SELECT ON bubblepost_v1.schema_info, bubblepost_v1.crypto_key TO :"app_role";
GRANT SELECT ON bubblepost_v1.reviewed_memory, bubblepost_v1.reviewed_history, bubblepost_v1.reviewed_diary,
    bubblepost_v1.indexable_memory
    TO :"app_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON
    bubblepost_v1.state, bubblepost_v1.quota_cache, bubblepost_v1.memory, bubblepost_v1.history,
    bubblepost_v1.diary, bubblepost_v1.collect, bubblepost_v1.usage, bubblepost_v1.event,
    bubblepost_v1.qq_login_credential, bubblepost_v1.memory_compression_draft,
    bubblepost_v1.content_item, bubblepost_v1.content_version, bubblepost_v1.content_chunk,
    bubblepost_v1.content_binding, bubblepost_v1.content_report, bubblepost_v1.content_request,
    bubblepost_v1.message_receipt, bubblepost_v1.ingress_control, bubblepost_v1.content_auth_account,
    bubblepost_v1.content_auth_session, bubblepost_v1.legacy_context_archive, bubblepost_v1.content_erasure,
    bubblepost_v1.content_dependency, bubblepost_v1.context_review, bubblepost_v1.article_index,
    bubblepost_v1.article_vector, bubblepost_v1.memory_index, bubblepost_v1.memory_vector TO :"app_role";

-- PgStore reads last_value and uses setval when advancing an identity sequence.
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA bubblepost_v1 TO :"app_role";

-- Applies to objects created by the same migration role in future releases.
ALTER DEFAULT PRIVILEGES IN SCHEMA bubblepost_v1
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_role";
ALTER DEFAULT PRIVILEGES IN SCHEMA bubblepost_v1
    GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO :"app_role";
COMMIT;
