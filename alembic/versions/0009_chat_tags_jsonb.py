"""Ensure chat_configs tag columns are JSONB (defensive migration).

The ORM declares ChatConfig.include_tags / exclude_tags as JSONB; on
databases created before the model switched to JSONB (or restored from
old dumps) the columns may still be plain `json`, which breaks the tag
rewriter in TagResolverService._apply_to_chats:

    operator does not exist: json @> jsonb

Revision ID: 0009_chat_tags_jsonb
Revises: 0008_posts_id_varchar
Create Date: 2026-09-26
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0009_chat_tags_jsonb"
down_revision: Union[str, None] = "0008_posts_id_varchar"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'chat_configs'
                  AND column_name = 'include_tags'
                  AND udt_name = 'json'
            ) THEN
                ALTER TABLE chat_configs
                    ALTER COLUMN include_tags TYPE jsonb USING include_tags::jsonb;
            END IF;
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'chat_configs'
                  AND column_name = 'exclude_tags'
                  AND udt_name = 'json'
            ) THEN
                ALTER TABLE chat_configs
                    ALTER COLUMN exclude_tags TYPE jsonb USING exclude_tags::jsonb;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    # jsonb -> json is a lossless no-op for list data; kept for symmetry.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'chat_configs'
                  AND column_name = 'include_tags'
                  AND udt_name = 'jsonb'
            ) THEN
                ALTER TABLE chat_configs
                    ALTER COLUMN include_tags TYPE json USING include_tags::json;
            END IF;
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'chat_configs'
                  AND column_name = 'exclude_tags'
                  AND udt_name = 'jsonb'
            ) THEN
                ALTER TABLE chat_configs
                    ALTER COLUMN exclude_tags TYPE json USING exclude_tags::json;
            END IF;
        END $$;
    """)
