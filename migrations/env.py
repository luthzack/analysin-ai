from logging.config import fileConfig

from alembic import context

from backend.database.connection import Base, get_engine
import backend.database.models  # noqa: F401  (registers models on Base.metadata)

config = context.config

if config.config_file_name is not None:
    # Keep application loggers alive when migrations run in-process (e.g. tests).
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# SQLAlchemy metadata for autogenerate
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = get_engine().url.render_as_string(hide_password=False)

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    with get_engine().connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
