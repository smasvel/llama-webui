"""Shared PostgreSQL configuration and short-lived transactional connections."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import tempfile
import uuid
from urllib.parse import urlsplit

from dotenv import load_dotenv
import psycopg
from psycopg import Error, IntegrityError
from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / 'data'
# Hard isolation boundary. llama-web only reads its database address from its
# private configuration directory. Repository .env files are deliberately never
# consulted because they can belong to a different application on the same host.
CONFIG_DIR = Path(os.environ.get('LLAMA_WEB_CONFIG_DIR', Path.home() / '.config' / 'llama-web'))
load_dotenv(CONFIG_DIR / 'database.env')
SCHEMA_PATH = Path(__file__).resolve().parent / 'database_schema.sql'


class Row(dict):
    """Named rows with positional access for scalar/aggregate queries."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


def row_factory(cursor):
    names = [column.name for column in cursor.description] if cursor.description else []
    return lambda values: Row(zip(names, values))


def connect(*, autocommit=False):
    url = os.environ.get('DATABASE_URL')
    if not url:
        raise RuntimeError('DATABASE_URL is required. Start the llama-web PostgreSQL service and configure database.env.')
    try:
        parsed = urlsplit(url)
        valid_target = (
            parsed.scheme in {'postgresql', 'postgres'}
            and parsed.username == 'postgres'
            and parsed.hostname in {'127.0.0.1', 'localhost', '::1'}
            and parsed.port == 18472
            and parsed.path == '/llama-web'
        )
    except ValueError:
        valid_target = False
    if not valid_target:
        raise RuntimeError('llama-web requires its dedicated PostgreSQL database on port 18472.')
    schema = os.environ.get('LLAMA_WEB_DATABASE_SCHEMA', 'public')
    if not re.fullmatch(r'[a-z_][a-z0-9_]*', schema):
        raise ValueError('Invalid LLAMA_WEB_DATABASE_SCHEMA')
    return psycopg.connect(url, connect_timeout=10, autocommit=autocommit,
        row_factory=row_factory, options=f'-c search_path={schema}')


def init_schema():
    with connect() as conn:
        conn.execute(SCHEMA_PATH.read_text())


@contextmanager
def temporary_schema():
    """Isolate integration fixtures on the configured test PostgreSQL instance."""
    name = 'llama_web_test_' + uuid.uuid4().hex
    previous = os.environ.get('LLAMA_WEB_DATABASE_SCHEMA')
    previous_skip_migration = os.environ.get('LLAMA_WEB_SKIP_LEGACY_CONFIG_MIGRATION')
    previous_agent_runtime = os.environ.get('LLAMA_WEB_AGENT_RUNTIME_DIR')
    agent_runtime = tempfile.TemporaryDirectory(prefix=name+'-agent-runtime-')
    with connect(autocommit=True) as conn:
        conn.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(name)))
    os.environ['LLAMA_WEB_DATABASE_SCHEMA'] = name
    os.environ['LLAMA_WEB_SKIP_LEGACY_CONFIG_MIGRATION'] = '1'
    os.environ['LLAMA_WEB_AGENT_RUNTIME_DIR'] = agent_runtime.name
    try:
        init_schema()
        yield name
    finally:
        if previous is None:
            os.environ.pop('LLAMA_WEB_DATABASE_SCHEMA', None)
        else:
            os.environ['LLAMA_WEB_DATABASE_SCHEMA'] = previous
        if previous_skip_migration is None:
            os.environ.pop('LLAMA_WEB_SKIP_LEGACY_CONFIG_MIGRATION', None)
        else:
            os.environ['LLAMA_WEB_SKIP_LEGACY_CONFIG_MIGRATION'] = previous_skip_migration
        if previous_agent_runtime is None:
            os.environ.pop('LLAMA_WEB_AGENT_RUNTIME_DIR', None)
        else:
            os.environ['LLAMA_WEB_AGENT_RUNTIME_DIR'] = previous_agent_runtime
        agent_runtime.cleanup()
        with connect(autocommit=True) as conn:
            conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(name)))
