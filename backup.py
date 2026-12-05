"""Private PostgreSQL snapshots to Cloudflare R2. No restore or deletion on startup."""
import argparse
import asyncio
import datetime as dt
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

log = logging.getLogger('gidroenergetikbot.backup')
TZ = ZoneInfo('Europe/Kyiv')
MAX_PUT = 5 * 1024**3


class BackupError(RuntimeError):
    """Only safe, non-secret messages may be included here."""


@dataclass(frozen=True)
class Config:
    endpoint: str
    bucket: str
    prefix: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    hour: int
    minute: int

    @classmethod
    def from_env(cls):
        names = ('R2_ACCOUNT_ID', 'R2_BUCKET', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY')
        values = {name: os.getenv(name, '').strip() for name in names}
        missing = [name for name in names if not values[name]]
        if missing:
            raise BackupError('Missing variables: ' + ', '.join(missing))
        account = values['R2_ACCOUNT_ID']
        if not re.fullmatch(r'[a-fA-F0-9]{32}', account):
            raise BackupError('Invalid R2_ACCOUNT_ID (expected 32 hexadecimal characters)')
        bucket = values['R2_BUCKET']
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', bucket):
            raise BackupError('Invalid R2_BUCKET')
        prefix = os.getenv('R2_PREFIX', 'gidroenergetikbot/production').strip().strip('/')
        if not prefix or not re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*', prefix):
            raise BackupError('Invalid R2_PREFIX')
        clock = os.getenv('BACKUP_TIME', '03:00')
        if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', clock):
            raise BackupError('BACKUP_TIME must be HH:MM in Europe/Kyiv')
        hour, minute = map(int, clock.split(':'))
        return cls(f'https://{account}.r2.cloudflarestorage.com', bucket, prefix,
                   values['R2_ACCESS_KEY_ID'], values['R2_SECRET_ACCESS_KEY'], hour, minute)


def client(config):
    import boto3
    from botocore.config import Config as S3Config
    return boto3.client('s3', endpoint_url=config.endpoint, region_name='auto',
                        aws_access_key_id=config.access_key, aws_secret_access_key=config.secret_key,
                        config=S3Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                                        connect_timeout=10, read_timeout=60,
                                        retries={'mode': 'standard', 'total_max_attempts': 3},
                                        request_checksum_calculation='when_required',
                                        response_checksum_validation='when_required'))


def daily_key(config, day):
    return f'{config.prefix}/daily/{day.isoformat()}.dump'


def manual_key(config, now):
    stamp = now.astimezone(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    return f'{config.prefix}/manual/{stamp}-{uuid.uuid4().hex[:12]}.dump'


def head(s3, config, key):
    from botocore.exceptions import ClientError
    try:
        return s3.head_object(Bucket=config.bucket, Key=key)
    except ClientError as exc:
        code = str(exc.response.get('Error', {}).get('Code', ''))
        if code in {'404', 'NoSuchKey', 'NotFound'}:
            return None
        raise


def valid_head(info):
    return bool(info and info.get('ContentLength', 0) > 0 and
                re.fullmatch(r'[a-f0-9]{64}', info.get('Metadata', {}).get('sha256', '')))


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def pg_tools(major):
    # Explicitly match the server major: dumping with a newer client does not
    # guarantee that restoration to the older server will succeed.
    base = Path('/usr/lib/postgresql') / str(major) / 'bin'
    tools = tuple(str(base / name) for name in ('pg_dump', 'pg_restore'))
    if not all(Path(tool).is_file() for tool in tools):
        tools = tuple(shutil.which(name) for name in ('pg_dump', 'pg_restore'))
    for tool in tools:
        if not tool:
            raise BackupError(f'PostgreSQL {major} client tools are missing')
        result = subprocess.run([tool, '--version'], capture_output=True, text=True, timeout=10)
        match = re.search(r'PostgreSQL\)\s+(\d+)', result.stdout)
        if result.returncode or not match or int(match.group(1)) != major:
            raise BackupError(f'Install pg_dump and pg_restore for PostgreSQL {major}')
    return tools


def make_dump(path):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    url = os.getenv('DATABASE_URL', '')
    if not url:
        raise BackupError('DATABASE_URL is missing')
    # Parse credentials safely; never place a password or URL in argv/logs.
    parts = conninfo_to_dict(url)
    mapping = {'host': 'PGHOST', 'hostaddr': 'PGHOSTADDR', 'port': 'PGPORT',
               'user': 'PGUSER', 'password': 'PGPASSWORD', 'dbname': 'PGDATABASE',
               'sslmode': 'PGSSLMODE', 'sslrootcert': 'PGSSLROOTCERT',
               'sslcert': 'PGSSLCERT', 'sslkey': 'PGSSLKEY', 'sslpassword': 'PGSSLPASSWORD',
               'channel_binding': 'PGCHANNELBINDING', 'connect_timeout': 'PGCONNECT_TIMEOUT',
               'target_session_attrs': 'PGTARGETSESSIONATTRS', 'application_name': 'PGAPPNAME',
               'options': 'PGOPTIONS'}
    if not {'host', 'user', 'dbname'} <= parts.keys() or parts.keys() - mapping.keys():
        raise BackupError('Unsupported DATABASE_URL connection parameters')
    with psycopg.connect(url, connect_timeout=10) as conn:
        major = conn.info.server_version // 10000
    dump, restore = pg_tools(major)
    # Do not pass bot or R2 credentials to child processes. Explicit PG settings
    # avoid accidentally using a different database from local defaults.
    env = {k: v for k, v in os.environ.items() if k in
           {'PATH', 'HOME', 'LANG', 'LC_ALL', 'LC_CTYPE', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'LD_LIBRARY_PATH'}}
    env.update({mapping[k]: v for k, v in parts.items()})
    env['PGCONNECT_TIMEOUT'] = '10'
    env['PGAPPNAME'] = 'gidroenergetikbot-backup'
    # Full consistent logical snapshot, including schema, data, sequences and indexes.
    result = subprocess.run([dump, '--format=custom', '--compress=6', '--no-password',
                             '--lock-wait-timeout=15s', '--file', str(path)],
                            env=env, capture_output=True, timeout=300)
    if result.returncode:
        # Raw stderr can contain sensitive connection details or data.
        raise BackupError(f'pg_dump failed (exit {result.returncode}, PostgreSQL {major})')
    if not path.is_file() or path.stat().st_size <= 0:
        raise BackupError('pg_dump produced an empty file')
    result = subprocess.run([restore, '--list', str(path)], env=env, capture_output=True, timeout=60)
    if result.returncode or b'TOC Entries:' not in result.stdout:
        raise BackupError('pg_restore could not read the archive table of contents')
    return major


def save(config, key, s3=None):
    """Create only if missing. No overwrite even if two workers race."""
    from botocore.exceptions import ClientError
    if s3 is None:
        s3 = client(config)
    existing = head(s3, config, key)
    if existing is not None:
        if not valid_head(existing):
            raise BackupError('Existing object lacks backup integrity metadata; inspect it manually')
        return 'exists', existing['ContentLength']
    with tempfile.TemporaryDirectory(prefix='gidro-backup-') as folder:
        path = Path(folder) / 'postgres.dump'
        major = make_dump(path)
        size = path.stat().st_size
        if size > MAX_PUT:
            raise BackupError('Snapshot exceeds single-upload limit (5 GiB); use multipart backup tooling')
        sha = digest(path)
        meta = {'sha256': sha, 'postgres-major': str(major),
                'created-utc': dt.datetime.now(dt.timezone.utc).isoformat()}
        try:
            with path.open('rb') as stream:
                s3.put_object(Bucket=config.bucket, Key=key, Body=stream, ContentLength=size,
                              ContentType='application/octet-stream', Metadata=meta, IfNoneMatch='*')
        except ClientError as exc:
            if str(exc.response.get('Error', {}).get('Code', '')) not in {'412', 'PreconditionFailed'}:
                raise
            existing = head(s3, config, key)
            if not valid_head(existing):
                raise BackupError('Concurrent backup is missing integrity metadata') from None
            return 'exists', existing['ContentLength']
        remote = head(s3, config, key)
        if not valid_head(remote) or remote['ContentLength'] != size or remote['Metadata']['sha256'] != sha:
            raise BackupError('R2 verification of object size or SHA-256 metadata failed')
        return 'uploaded', size


def download(config, key, path):
    """Download and verify bytes, never overwrite local files or restore into a DB."""
    if not key.startswith(config.prefix + '/') or not key.endswith('.dump'):
        raise BackupError('Object key is outside configured backup prefix')
    s3 = client(config)
    info = head(s3, config, key)
    if not valid_head(info):
        raise BackupError('Backup object is missing or lacks integrity metadata')
    path = Path(path)
    if path.exists():
        raise BackupError('Destination file already exists')
    with tempfile.TemporaryDirectory(prefix='.gidro-restore-', dir=path.parent) as folder:
        temp = Path(folder) / 'download.dump'
        s3.download_file(config.bucket, key, str(temp))
        if temp.stat().st_size != info['ContentLength'] or digest(temp) != info['Metadata']['sha256']:
            raise BackupError('Downloaded file failed SHA-256/size verification')
        # Exclusive creation prevents overwriting a file that appeared meanwhile.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            with os.fdopen(fd, 'wb') as out, temp.open('rb') as inp:
                shutil.copyfileobj(inp, out)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return info['Metadata'].get('postgres-major', 'unknown')


def safe_error(exc):
    if isinstance(exc, BackupError):
        return str(exc)
    # Do not include third-party error text, signed requests or credentials.
    from botocore.exceptions import ClientError
    if isinstance(exc, ClientError):
        code = str(exc.response.get('Error', {}).get('Code', 'Unknown'))
        return 'R2 API error: ' + (code if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', code) else 'Unknown')
    return type(exc).__name__


def due_day(now, completed, hour, minute):
    today = now.date()
    if completed == today:
        return None
    # First successful check per process: fill today's gap immediately.
    if completed is None or (now.hour, now.minute) >= (hour, minute):
        return today
    return None


async def backup_loop():
    if os.getenv('BACKUP_ENABLED', '0') != '1':
        log.info('R2 backup disabled (BACKUP_ENABLED=0)')
        return
    completed = None
    while True:
        try:
            config = Config.from_env()
            now = dt.datetime.now(TZ)
            day = due_day(now, completed, config.hour, config.minute)
            if day is not None:
                key = daily_key(config, day)
                # pg_dump and R2 IO run in a thread, not the Telegram event loop.
                status, size = await asyncio.to_thread(save, config, key)
                completed = day
                log.info('R2 backup %s: %s (%s bytes)', status, key, size)
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error('R2 backup failed: %s; retry in 10 minutes', safe_error(exc))
            await asyncio.sleep(600)


def main():
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--now', action='store_true', help='Create a new uniquely named manual snapshot')
    group.add_argument('--download', metavar='KEY', help='Download and verify an R2 snapshot, without restoring it')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if bool(args.download) != bool(args.output):
        parser.error('--download and --output must be used together')
    try:
        config = Config.from_env()
        if args.download:
            major = download(config, args.download, args.output)
            print(f'Download verified (SHA-256); PostgreSQL major: {major}')
        else:
            now = dt.datetime.now(TZ)
            key = manual_key(config, now) if args.now else daily_key(config, now.date())
            status, size = save(config, key)
            print(f'R2 backup {status}: {key} ({size} bytes)')
    except Exception as exc:
        log.error('R2 backup operation failed: %s', safe_error(exc))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
