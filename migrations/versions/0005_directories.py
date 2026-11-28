"""B07 — configurable directories, custom field definitions and typed values."""

from alembic import op

revision = "0005_directories"
down_revision = "0004_branches"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    -- Six system dictionaries exposed by §09. Only the contractor catalogue is regional.
    CREATE TABLE dictionaries (
      key text PRIMARY KEY
        CHECK (key IN ('resource','type','equipment','job','incident','contractor')),
      label text NOT NULL CHECK (btrim(label) <> ''),
      regional boolean NOT NULL DEFAULT false,
      is_system boolean NOT NULL DEFAULT true,
      sort_order integer NOT NULL DEFAULT 0,
      archived boolean NOT NULL DEFAULT false,
      created_at timestamptz NOT NULL DEFAULT now(),
      CHECK (NOT regional OR key = 'contractor')
    );

    INSERT INTO dictionaries(key,label,regional,sort_order) VALUES
      ('resource','Ресурсы',false,1),
      ('type','Типы ОПС',false,2),
      ('equipment','Виды оборудования',false,3),
      ('job','Виды работ',false,4),
      ('incident','Виды инцидентов',false,5),
      ('contractor','Подрядчики',true,6);

    -- Stable catalogue entries. UNIQUE(dictionary, code) is the future CSV import key;
    -- id is the immutable reference used by cards and API clients.
    CREATE TABLE dictionary_items (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      dictionary text NOT NULL REFERENCES dictionaries(key),
      code text NOT NULL CHECK (btrim(code) <> ''),
      name text NOT NULL CHECK (btrim(name) <> ''),
      unit text,
      tariff_bands jsonb,
      frequency_days integer,
      region_id integer REFERENCES regions(region_code),
      contact text,
      contract_ref text,
      attrs jsonb NOT NULL DEFAULT '{}'::jsonb,
      archived boolean NOT NULL DEFAULT false,
      sort_order integer NOT NULL DEFAULT 0,
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now(),
      updated_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (dictionary, code),
      CHECK (dictionary <> 'resource' OR (unit IS NOT NULL AND btrim(unit) <> '')),
      CHECK (dictionary = 'resource' OR unit IS NULL),
      CHECK (dictionary = 'resource' OR tariff_bands IS NULL),
      CHECK (tariff_bands IS NULL OR jsonb_typeof(tariff_bands) = 'array'),
      CHECK (dictionary <> 'job' OR frequency_days IS NOT NULL),
      CHECK (dictionary = 'job' OR frequency_days IS NULL),
      CHECK (frequency_days IS NULL OR (frequency_days >= 1 AND frequency_days <= 2147483647)),
      CHECK (dictionary <> 'contractor' OR (
        region_id IS NOT NULL
        AND contact IS NOT NULL AND btrim(contact) <> ''
        AND contract_ref IS NOT NULL AND btrim(contract_ref) <> ''
      )),
      CHECK (dictionary = 'contractor' OR
        (region_id IS NULL AND contact IS NULL AND contract_ref IS NULL))
    );

    CREATE INDEX dictionary_items_scope_idx ON dictionary_items(dictionary, archived, id);
    CREATE INDEX dictionary_items_contractor_region_idx
      ON dictionary_items(region_id, id) WHERE dictionary = 'contractor';

    -- Type entries already referenced by offices keep their current stable value.
    INSERT INTO dictionary_items(id,dictionary,code,name,sort_order)
    VALUES ('standard','type','standard','Стандартный',1),
           ('flagship','type','flagship','Флагманский',2)
    ON CONFLICT (dictionary, code) DO NOTHING;

    INSERT INTO dictionary_items(id,dictionary,code,name)
    SELECT DISTINCT b.type_id, 'type', b.type_id, b.type_id
    FROM offices b
    WHERE b.type_id IS NOT NULL AND btrim(b.type_id) <> ''
    ON CONFLICT DO NOTHING;

    -- B06 allowed NULL, empty and whitespace-only type_id. Only a real catalogue ID
    -- may reference dictionary_items; NULL means no type was assigned.
    UPDATE offices SET type_id = NULL
    WHERE type_id IS NOT NULL AND btrim(type_id) = '';

    ALTER TABLE offices
      ADD CONSTRAINT offices_type_id_fkey FOREIGN KEY (type_id) REFERENCES dictionary_items(id);

    -- Typed, per-field versioned values live on the parent card (DATABASE.md).
    ALTER TABLE offices
      ADD COLUMN custom jsonb NOT NULL DEFAULT '{}'::jsonb
      CHECK (jsonb_typeof(custom) = 'object');

    CREATE TABLE custom_field_definitions (
      id text PRIMARY KEY CHECK (btrim(id) <> ''),
      name text NOT NULL CHECK (btrim(name) <> ''),
      entity_type text NOT NULL
        CHECK (entity_type IN ('branch','equipment','planned_work','ticket','reading')),
      value_type text NOT NULL
        CHECK (value_type IN ('text','number','date','boolean')),
      writer_roles jsonb NOT NULL
        CHECK (jsonb_typeof(writer_roles) = 'array'
               AND jsonb_array_length(writer_roles) >= 1
               AND writer_roles <@ '["E","M","Z","R"]'::jsonb),
      archived boolean NOT NULL DEFAULT false,
      sort_order integer NOT NULL DEFAULT 0,
      version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
      created_at timestamptz NOT NULL DEFAULT now(),
      updated_at timestamptz NOT NULL DEFAULT now()
    );

    CREATE INDEX custom_field_definitions_entity_idx
      ON custom_field_definitions(entity_type, archived, id);
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE custom_field_definitions;
    ALTER TABLE offices DROP COLUMN custom;
    ALTER TABLE offices DROP CONSTRAINT offices_type_id_fkey;
    DROP TABLE dictionary_items;
    DROP TABLE dictionaries;
    """)
