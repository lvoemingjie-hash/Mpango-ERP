"""Frozen tenant DDL for baseline 047, shared by migration and fresh bootstrap."""

from sqlalchemy import text

OPENING_STOCK_REVISION = '047_owner_opening_stock'

OPENING_STOCK_DDL = (
    """CREATE TABLE {q}.opening_stock_records (
        sku_id UUID PRIMARY KEY,
        birth_stock_id UUID NOT NULL,
        birth_revision BIGINT NOT NULL CHECK (birth_revision > 0),
        runtime_epoch UUID NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        invalidated BOOLEAN NOT NULL DEFAULT false,
        request_key VARCHAR(64) UNIQUE,
        fingerprint VARCHAR(64),
        movement_id UUID UNIQUE REFERENCES {q}.inventory_movements(id) ON DELETE RESTRICT,
        receipt JSONB,
        CHECK ((request_key IS NULL AND fingerprint IS NULL AND movement_id IS NULL AND receipt IS NULL)
            OR (request_key IS NOT NULL AND fingerprint IS NOT NULL AND movement_id IS NOT NULL AND receipt IS NOT NULL AND invalidated))
    )""",
    """CREATE FUNCTION {q}.invalidate_opening_stock() RETURNS trigger
       LANGUAGE plpgsql SET search_path=pg_catalog AS $opening$
       BEGIN
           IF TG_OP = 'TRUNCATE' THEN
               UPDATE {q}.opening_stock_records SET invalidated=true WHERE NOT invalidated;
               RETURN NULL;
           END IF;
           IF TG_TABLE_NAME = 'skus' THEN
               IF TG_OP = 'UPDATE' AND ROW(OLD.id,OLD.is_deleted,OLD.catalog_product_id,OLD.sku_code,OLD.unit,OLD.package_quantity)
                   IS NOT DISTINCT FROM ROW(NEW.id,NEW.is_deleted,NEW.catalog_product_id,NEW.sku_code,NEW.unit,NEW.package_quantity)
               THEN RETURN NULL; END IF;
               UPDATE {q}.opening_stock_records SET invalidated=true WHERE sku_id=OLD.id AND NOT invalidated;
               RETURN NULL;
           END IF;
           IF TG_TABLE_NAME = 'inventory_stocks' AND TG_OP = 'UPDATE' THEN
               IF ROW(OLD.id,OLD.sku_id,OLD.quantity_on_hand,OLD.quantity_reserved,OLD.stock_revision,OLD.is_deleted)
                   IS NOT DISTINCT FROM ROW(NEW.id,NEW.sku_id,NEW.quantity_on_hand,NEW.quantity_reserved,NEW.stock_revision,NEW.is_deleted)
               THEN RETURN NULL; END IF;
           END IF;
           IF TG_OP <> 'INSERT' THEN
               UPDATE {q}.opening_stock_records SET invalidated=true WHERE sku_id=OLD.sku_id AND NOT invalidated;
           END IF;
           IF TG_OP <> 'DELETE' THEN
               UPDATE {q}.opening_stock_records SET invalidated=true WHERE sku_id=NEW.sku_id AND NOT invalidated;
           END IF;
           RETURN NULL;
       END; $opening$""",
    """CREATE TRIGGER opening_stock_changed AFTER INSERT OR UPDATE OR DELETE ON {q}.inventory_stocks
       FOR EACH ROW EXECUTE FUNCTION {q}.invalidate_opening_stock()""",
    """CREATE TRIGGER opening_movement_changed AFTER INSERT OR UPDATE OR DELETE ON {q}.inventory_movements
       FOR EACH ROW EXECUTE FUNCTION {q}.invalidate_opening_stock()""",
    """CREATE TRIGGER opening_sku_changed AFTER UPDATE OF id,is_deleted,catalog_product_id,sku_code,unit,package_quantity
       OR DELETE ON {q}.skus FOR EACH ROW EXECUTE FUNCTION {q}.invalidate_opening_stock()""",
    """CREATE TRIGGER opening_stock_truncated AFTER TRUNCATE ON {q}.inventory_stocks
       FOR EACH STATEMENT EXECUTE FUNCTION {q}.invalidate_opening_stock()""",
    """CREATE TRIGGER opening_movement_truncated AFTER TRUNCATE ON {q}.inventory_movements
       FOR EACH STATEMENT EXECUTE FUNCTION {q}.invalidate_opening_stock()""",
    """CREATE FUNCTION {q}.protect_opening_stock() RETURNS trigger
       LANGUAGE plpgsql SET search_path=pg_catalog AS $opening$
       BEGIN
           IF TG_OP <> 'UPDATE' THEN RAISE EXCEPTION 'OPENING_STOCK_RECORD_IMMUTABLE'; END IF;
           IF ROW(OLD.sku_id,OLD.birth_stock_id,OLD.birth_revision,OLD.runtime_epoch,OLD.created_at)
                   IS DISTINCT FROM ROW(NEW.sku_id,NEW.birth_stock_id,NEW.birth_revision,NEW.runtime_epoch,NEW.created_at)
               OR (OLD.invalidated AND NOT NEW.invalidated)
               OR (OLD.movement_id IS NOT NULL AND NEW IS DISTINCT FROM OLD)
           THEN RAISE EXCEPTION 'OPENING_STOCK_RECORD_IMMUTABLE'; END IF;
           RETURN NEW;
       END; $opening$""",
    """CREATE TRIGGER opening_record_immutable BEFORE UPDATE OR DELETE ON {q}.opening_stock_records
       FOR EACH ROW EXECUTE FUNCTION {q}.protect_opening_stock()""",
    """CREATE TRIGGER opening_record_no_truncate BEFORE TRUNCATE ON {q}.opening_stock_records
       FOR EACH STATEMENT EXECUTE FUNCTION {q}.protect_opening_stock()""",
    """CREATE FUNCTION {q}.protect_opening_movement() RETURNS trigger
       LANGUAGE plpgsql SET search_path=pg_catalog AS $opening$
       BEGIN
           IF OLD.movement_type='opening_stock' THEN RAISE EXCEPTION 'OPENING_STOCK_MOVEMENT_IMMUTABLE'; END IF;
           IF TG_OP='UPDATE' THEN
               IF NEW.movement_type='opening_stock' THEN RAISE EXCEPTION 'OPENING_STOCK_MOVEMENT_IMMUTABLE'; END IF;
               RETURN NEW;
           END IF;
           RETURN OLD;
       END; $opening$""",
    """CREATE TRIGGER opening_movement_immutable BEFORE UPDATE OR DELETE ON {q}.inventory_movements
       FOR EACH ROW EXECUTE FUNCTION {q}.protect_opening_movement()""",
)


async def opening_stock_catalog_present(db, schema: str) -> bool:
    """The head alone cannot establish provenance if the tenant guards are absent."""
    return bool(await db.scalar(text('''
        SELECT EXISTS (
            SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=:s AND c.relname='opening_stock_records' AND c.relkind='r'
                AND pg_get_userbyid(c.relowner)='mpango_app'
        ) AND 8 = (
            SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_proc p ON p.oid=t.tgfoid
            WHERE n.nspname=:s AND p.pronamespace=n.oid AND t.tgenabled='O' AND NOT t.tgisinternal
                AND NOT p.prosecdef AND (c.relname,t.tgname,p.proname,t.tgtype) IN (
                    ('inventory_stocks','opening_stock_changed','invalidate_opening_stock',29),
                    ('inventory_movements','opening_movement_changed','invalidate_opening_stock',29),
                    ('skus','opening_sku_changed','invalidate_opening_stock',25),
                    ('inventory_stocks','opening_stock_truncated','invalidate_opening_stock',32),
                    ('inventory_movements','opening_movement_truncated','invalidate_opening_stock',32),
                    ('opening_stock_records','opening_record_immutable','protect_opening_stock',27),
                    ('opening_stock_records','opening_record_no_truncate','protect_opening_stock',34),
                    ('inventory_movements','opening_movement_immutable','protect_opening_movement',27)
                )
        )
    '''), {'s': schema}))
