"""datastore cible par disque pour chaque VM d'un plan (03/12/2026).

Demande utilisateur : une VM dont la taille totale des disques dépasse la
place libre d'une seule LUN de destination doit pouvoir répartir ses disques
sur plusieurs datastores. Liste JSON dans `plan_vms.disk_mappings` :
`{device_key, label, capacity_bytes, tgt_datastore_urn, tgt_datastore_name}`.
`tgt_datastore_urn`/`tgt_datastore_name` restent le datastore par défaut
(disques sans entrée ou sans urn).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-03
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("plan_vms", sa.Column("disk_mappings", sa.JSON(), nullable=False,
                                        server_default=sa.text("'[]'")))


def downgrade() -> None:
    op.drop_column("plan_vms", "disk_mappings")
