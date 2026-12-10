"""PostgreSQL enforcement of the append-only audit ledger (FR-ADM-03).

Two layers, because either alone has a gap:
  * REVOKE UPDATE/DELETE/TRUNCATE from PUBLIC and from the migrating role, so ordinary
    application sessions get "permission denied". (The owner can re-GRANT; a superuser bypasses.)
  * BEFORE UPDATE/DELETE row triggers and a BEFORE TRUNCATE trigger that raise, which also
    stop a role that was re-granted privileges. Only a superuser dropping the trigger gets past.
"""

from django.db import migrations

FORWARD = """
CREATE OR REPLACE FUNCTION core_auditlogentry_block_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'AuditLogEntry is append-only: % denied', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER core_auditlogentry_no_update_delete
    BEFORE UPDATE OR DELETE ON core_auditlogentry
    FOR EACH ROW EXECUTE FUNCTION core_auditlogentry_block_mutation();

CREATE TRIGGER core_auditlogentry_no_truncate
    BEFORE TRUNCATE ON core_auditlogentry
    FOR EACH STATEMENT EXECUTE FUNCTION core_auditlogentry_block_mutation();

REVOKE UPDATE, DELETE, TRUNCATE ON core_auditlogentry FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE ON core_auditlogentry FROM CURRENT_USER;
"""

REVERSE = """
GRANT UPDATE, DELETE, TRUNCATE ON core_auditlogentry TO CURRENT_USER;
DROP TRIGGER IF EXISTS core_auditlogentry_no_truncate ON core_auditlogentry;
DROP TRIGGER IF EXISTS core_auditlogentry_no_update_delete ON core_auditlogentry;
DROP FUNCTION IF EXISTS core_auditlogentry_block_mutation();
"""


class Migration(migrations.Migration):
    dependencies = [("core", "0001_initial")]
    operations = [migrations.RunSQL(sql=FORWARD, reverse_sql=REVERSE)]
