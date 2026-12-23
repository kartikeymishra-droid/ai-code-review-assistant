import os

from alembic import context
from sqlalchemy import create_engine

from reviewer.models import Base

# Read directly, so migrations do not need the application's other secrets.
url = os.environ["DATABASE_URL"]

engine = create_engine(url)
with engine.connect() as connection:
    context.configure(
        connection=connection, target_metadata=Base.metadata, compare_server_default=True
    )
    with context.begin_transaction():
        context.run_migrations()
