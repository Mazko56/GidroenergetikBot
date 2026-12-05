import asyncio
import datetime as dt
import hashlib
import os
from pathlib import Path
import tempfile
import sys
import types
import unittest
from unittest.mock import patch, Mock, AsyncMock
from botocore.exceptions import ClientError
import backup

C = backup.Config('https://test.r2.cloudflarestorage.com', 'test-bucket', 'project/prod', 'key', 'secret', 3, 0)
DATA = b'PGDMP-test fixture'


def api_error(code):
    return ClientError({'Error': {'Code': code, 'Message': 'private'}}, 'test')


class FakeR2:
    def __init__(self):
        self.objects = {}
        self.puts = 0
    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise api_error('404')
        data, meta = self.objects[Key]
        return {'ContentLength': len(data), 'Metadata': meta}
    def put_object(self, **kwargs):
        assert kwargs['IfNoneMatch'] == '*'
        key = kwargs['Key']
        if key in self.objects:
            raise api_error('PreconditionFailed')
        self.puts += 1
        self.objects[key] = (kwargs['Body'].read(), kwargs['Metadata'])
    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self.objects[key][0])


def fake_dump(path):
    path.write_bytes(DATA)
    return 17


class BackupTests(unittest.TestCase):
    def test_config_validation(self):
        env = {'R2_ACCOUNT_ID': 'a'*32, 'R2_BUCKET':'test-bucket', 'R2_ACCESS_KEY_ID':'key', 'R2_SECRET_ACCESS_KEY':'secret', 'BACKUP_TIME':'03:00'}
        with patch.dict(os.environ, env, clear=True):
            c = backup.Config.from_env()
            self.assertEqual(c.hour, 3)
            self.assertNotIn('secret', repr(c))
            self.assertTrue(c.endpoint.startswith('https://'))
            os.environ['BACKUP_TIME'] = '24:01'
            with self.assertRaises(backup.BackupError): backup.Config.from_env()
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(backup.BackupError): backup.Config.from_env()
    def test_daily_schedule(self):
        a = dt.datetime(2026,12,5,1,0,tzinfo=backup.TZ)
        yesterday = a.date()-dt.timedelta(days=1)
        self.assertEqual(backup.due_day(a,None,3,0),a.date())
        self.assertIsNone(backup.due_day(a,yesterday,3,0))
        self.assertIsNone(backup.due_day(a,a.date(),3,0))
        self.assertEqual(backup.due_day(a.replace(hour=3),yesterday,3,0),a.date())
        self.assertEqual(backup.daily_key(C,a.date()),'project/prod/daily/2026-12-05.dump')
        self.assertNotEqual(backup.manual_key(C,a),backup.manual_key(C,a))
    def test_upload_dedup_and_cleanup(self):
        s3 = FakeR2(); paths=[]
        def dump(path): paths.append(path); return fake_dump(path)
        with patch('backup.make_dump', side_effect=dump) as d:
            self.assertEqual(backup.save(C,'key',s3),('uploaded',len(DATA)))
            self.assertEqual(backup.save(C,'key',s3),('exists',len(DATA)))
            self.assertEqual(d.call_count,1)
        self.assertEqual(s3.puts,1)
        self.assertEqual(s3.objects['key'][1]['sha256'],hashlib.sha256(DATA).hexdigest())
        self.assertFalse(paths[0].exists())
    def test_no_overwrite_bad_metadata(self):
        s3 = FakeR2(); s3.objects['key']=(b'old',{})
        with patch('backup.make_dump') as d:
            with self.assertRaises(backup.BackupError): backup.save(C,'key',s3)
            d.assert_not_called()
        self.assertEqual(s3.puts,0)
    def test_no_upload_on_failed_dump(self):
        s3=FakeR2(); paths=[]
        def fail(path):
            paths.append(path); path.write_bytes(b'partial'); raise backup.BackupError('failure')
        with patch('backup.make_dump',side_effect=fail):
            with self.assertRaises(backup.BackupError): backup.save(C,'key',s3)
        self.assertEqual(s3.puts,0); self.assertFalse(paths[0].exists())
    def test_auth_error_not_missing(self):
        s3=Mock(); s3.head_object.side_effect=api_error('AccessDenied')
        with patch('backup.make_dump') as d:
            with self.assertRaises(ClientError): backup.save(C,'key',s3)
            d.assert_not_called()
    def test_race_does_not_overwrite(self):
        s3=FakeR2(); original=s3.put_object
        def race(**kwargs):
            original(**kwargs); raise api_error('PreconditionFailed')
        s3.put_object=race
        with patch('backup.make_dump',side_effect=fake_dump):
            self.assertEqual(backup.save(C,'key',s3),('exists',len(DATA)))
        self.assertEqual(s3.puts,1)
    def test_download_checksum_and_existing_file(self):
        s3=FakeR2(); key='project/prod/daily/2026-12-05.dump'
        with patch('backup.make_dump',side_effect=fake_dump): backup.save(C,key,s3)
        with tempfile.TemporaryDirectory() as folder, patch('backup.client',return_value=s3):
            target=Path(folder)/'good.dump'
            self.assertEqual(backup.download(C,key,target),'17')
            self.assertEqual(target.read_bytes(),DATA)
            with self.assertRaises(backup.BackupError): backup.download(C,key,target)
            s3.objects[key]=(b'x'*len(DATA),s3.objects[key][1])
            broken=Path(folder)/'broken.dump'
            with self.assertRaises(backup.BackupError): backup.download(C,key,broken)
            self.assertFalse(broken.exists())
    def test_safe_error(self):
        self.assertEqual(backup.safe_error(ValueError('password=secret')),'ValueError')
        self.assertEqual(backup.safe_error(api_error('AccessDenied')),'R2 API error: AccessDenied')
    def test_backup_disabled(self):
        with patch.dict(os.environ,{'BACKUP_ENABLED':'0'}), patch('backup.save') as s:
            asyncio.run(backup.backup_loop()); s.assert_not_called()
    def test_retry_loop(self):
        sleeper=AsyncMock(side_effect=[None,asyncio.CancelledError()])
        with patch.dict(os.environ,{'BACKUP_ENABLED':'1'}), patch.object(backup.Config,'from_env',return_value=C), patch('backup.save',side_effect=[RuntimeError('secret'),('uploaded',42)]) as s, patch('backup.asyncio.sleep',sleeper):
            with self.assertRaises(asyncio.CancelledError): asyncio.run(backup.backup_loop())
        self.assertEqual(s.call_count,2)
        self.assertEqual([c.args[0] for c in sleeper.await_args_list],[600,60])

    def test_dump_uses_matching_client_and_private_env(self):
        driver=types.ModuleType('psycopg'); info=types.ModuleType('psycopg.conninfo')
        info.conninfo_to_dict=Mock(return_value={'host':'private','port':'5432','user':'postgres','password':'db-secret','dbname':'railway'})
        connection=Mock(); connection.info.server_version=170005
        cm=Mock(); cm.__enter__=Mock(return_value=connection); cm.__exit__=Mock(return_value=False)
        driver.connect=Mock(return_value=cm)
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'db.dump'
            calls=[]
            def run(args,**kwargs):
                calls.append((args,kwargs))
                if args[0]=='pg_dump': path.write_bytes(DATA)
                return Mock(returncode=0,stdout=b'TOC Entries: 20')
            with patch.dict(sys.modules,{'psycopg':driver,'psycopg.conninfo':info}), patch.dict(os.environ,{'DATABASE_URL':'postgresql://fake','BOT_TOKEN':'bot-secret','R2_SECRET_ACCESS_KEY':'r2-secret'}), patch('backup.pg_tools',return_value=('pg_dump','pg_restore')) as tools, patch('backup.subprocess.run',side_effect=run):
                self.assertEqual(backup.make_dump(path),17)
            tools.assert_called_once_with(17)
            args,kwargs=calls[0]
            self.assertNotIn('db-secret',' '.join(args)); self.assertEqual(kwargs['env']['PGPASSWORD'],'db-secret')
            self.assertNotIn('R2_SECRET_ACCESS_KEY',kwargs['env']); self.assertNotIn('BOT_TOKEN',kwargs['env'])
            self.assertIn('--format=custom',args); self.assertIn('--list',calls[1][0])
