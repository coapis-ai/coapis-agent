"""rename open_api_keys -> coapis_api_keys (0036)

Revision ID: 0036_coapis_api_rename
Revises: 0035_scenes_sort_order
Create Date: 2026-12-19

对外 API 钥匙数据层去歧义改名（openapi -> coapisapi，2026-12-19 小蜜蜂指示，
避免与 Swagger/OpenAPI 规范名混淆）：

1. 表 ``open_api_keys`` -> ``coapis_api_keys``，索引随迁：
   ``uq_open_api_keys_key_hash`` -> ``uq_coapis_api_keys_key_hash``、
   ``ix_open_api_keys_scene`` -> ``ix_coapis_api_keys_scene``。
2. 数据值 ``external_bindings.external_system = 'openapi'`` -> ``'coapisapi'``
   （COAPIS_API_PROVIDER 的存储值；只动本值，'oa_test' 等其他 provider 不碰）。

防御式写法（0032 守卫同款惯例）：0001_initial 按当前 ORM metadata 全量建表，
**新库**上 0001 建出的已经是 ``coapis_api_keys``（模型已改名），旧表根本不存在；
只有**存量库**才需要这里的 RENAME。故 rename 以「旧表在且新表不在」为闸门，
幂等可重入。索引改名 SQLite 无 ALTER INDEX RENAME（alembic 1.20 也无
rename_index 原语），走 DROP+CREATE 复刻模型定义；PG 走原生 RENAME。

刻意不动（避免破坏性）：
- 历史迁移 0032/0033 里的旧表名（append-only；0032 守卫已同步认新名）。
- 已建用户的旧用户名 ``openapi_<标识>``（稳定标识符，绑定指向 user_id，
  改名会断绑定；新用户前缀已为 ``coapisapi_``）。
- 审计历史 ``action='openapi_chat'``（历史记录不改写，新记录写 coapisapi_chat）。
- URL ``/open/v1`` 与管理 API ``/api/admin/open-keys``（破坏性，另行拍板）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0036_coapis_api_rename"
down_revision: Union[str, None] = "0035_scenes_sort_order"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables() -> set:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables()
    if "open_api_keys" in tables and "coapis_api_keys" not in tables:
        # 1. 表改名（SQLite 3.25+：RENAME TO 自动改写索引/触发器里的表名引用）
        op.rename_table("open_api_keys", "coapis_api_keys")
        # 2. 索引改名（RENAME TABLE 不改索引自身名字）
        if bind.dialect.name == "sqlite":
            op.execute("DROP INDEX IF EXISTS uq_open_api_keys_key_hash")
            op.execute(
                "CREATE UNIQUE INDEX uq_coapis_api_keys_key_hash "
                "ON coapis_api_keys (key_hash)"
            )
            op.execute("DROP INDEX IF EXISTS ix_open_api_keys_scene")
            op.execute(
                "CREATE INDEX ix_coapis_api_keys_scene ON coapis_api_keys (scene_id)"
            )
        else:
            op.execute(
                "ALTER INDEX uq_open_api_keys_key_hash "
                "RENAME TO uq_coapis_api_keys_key_hash"
            )
            op.execute(
                "ALTER INDEX ix_open_api_keys_scene "
                "RENAME TO ix_coapis_api_keys_scene"
            )
    # 3. provider 值改名（幂等；新库无 openapi 行则空转）
    op.execute(
        "UPDATE external_bindings SET external_system = 'coapisapi' "
        "WHERE external_system = 'openapi'"
    )


def downgrade() -> None:
    bind = op.get_bind()
    op.execute(
        "UPDATE external_bindings SET external_system = 'openapi' "
        "WHERE external_system = 'coapisapi'"
    )
    tables = _tables()
    if "coapis_api_keys" in tables and "open_api_keys" not in tables:
        if bind.dialect.name == "sqlite":
            op.execute("DROP INDEX IF EXISTS uq_coapis_api_keys_key_hash")
            op.execute(
                "CREATE UNIQUE INDEX uq_open_api_keys_key_hash "
                "ON open_api_keys (key_hash)"
            )
            op.execute("DROP INDEX IF EXISTS ix_coapis_api_keys_scene")
            op.execute(
                "CREATE INDEX ix_open_api_keys_scene ON open_api_keys (scene_id)"
            )
        else:
            op.execute(
                "ALTER INDEX uq_coapis_api_keys_key_hash "
                "RENAME TO uq_open_api_keys_key_hash"
            )
            op.execute(
                "ALTER INDEX ix_open_api_keys_scene "
                "RENAME TO ix_open_api_keys_scene"
            )
        op.rename_table("coapis_api_keys", "open_api_keys")
