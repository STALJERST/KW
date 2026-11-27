"""Add domain checks, participant lookup index and optimistic versioning.

Revision ID: 0002_integrity
Revises: 0001_initial
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_integrity"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("conversations", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    op.alter_column("conversations", "version", server_default=None)

    op.create_check_constraint("ck_users_username_length", "users", "char_length(username) >= 3")
    op.create_check_constraint("ck_users_email_length", "users", "char_length(email) >= 3")
    op.create_check_constraint("ck_conversations_type_valid", "conversations", "type IN ('direct', 'group')")
    op.create_check_constraint("ck_conversations_version_positive", "conversations", "version > 0")
    op.create_check_constraint("ck_participants_role_valid", "conversation_participants", "role IN ('owner', 'member')")
    op.create_check_constraint("ck_messages_content_length", "messages", "char_length(content) <= 2048")
    op.create_check_constraint("ck_attachments_size_range", "attachments", "size_byte > 0 AND size_byte <= 10485760")
    op.create_check_constraint("ck_attachments_file_name", "attachments", "char_length(file_name) > 0")
    op.create_check_constraint("ck_attachments_mime_type", "attachments", "char_length(mime_type) > 0")
    op.create_index("ix_conversation_participants_user_id", "conversation_participants", ["user_id"], unique=False)
    op.drop_constraint("uq_conversation_user", "conversation_participants", type_="unique")


def downgrade() -> None:
    op.create_unique_constraint("uq_conversation_user", "conversation_participants", ["conversation_id", "user_id"])
    op.drop_index("ix_conversation_participants_user_id", table_name="conversation_participants")
    op.drop_constraint("ck_attachments_mime_type", "attachments", type_="check")
    op.drop_constraint("ck_attachments_file_name", "attachments", type_="check")
    op.drop_constraint("ck_attachments_size_range", "attachments", type_="check")
    op.drop_constraint("ck_messages_content_length", "messages", type_="check")
    op.drop_constraint("ck_participants_role_valid", "conversation_participants", type_="check")
    op.drop_constraint("ck_conversations_version_positive", "conversations", type_="check")
    op.drop_constraint("ck_conversations_type_valid", "conversations", type_="check")
    op.drop_constraint("ck_users_email_length", "users", type_="check")
    op.drop_constraint("ck_users_username_length", "users", type_="check")
    op.drop_column("conversations", "version")
