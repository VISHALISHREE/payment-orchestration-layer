from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Shared declarative base. Models here map to tables that already exist
    in the database (created by migrations/versions/729c4f4a4d44_initial_schema.py)
    — this module defines no new tables and runs no migrations itself.
    """
