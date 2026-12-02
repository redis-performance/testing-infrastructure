#!/usr/bin/env python3
"""The API behind the exercise page ("Conquer the Flag").

Listens on 127.0.0.1 only. nginx authenticates every request (HTTP basic auth) and names the user in
X-Ctf-User; a request without that header, or not from this machine, is refused.

A candidate (user c-<id>) can read their own keys, save an executive summary, upload agent transcripts,
and have page events recorded. A manager (user admin-1 or admin-2) can list, add, change and remove
candidates and read what they did. State lives in the site bucket:

    state/<user>.json     first and last sign-in, events
    summary/<user>.md     the executive summary
    uploads/<user>/...    uploaded transcripts

Candidates themselves are SSM SecureString parameters (see the module README); after a change this
service touches a file that makes systemd reload the credentials.
"""
import datetime
import json
import os
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3
from botocore.exceptions import ClientError

REGION = os.environ['REGION']
BUCKET = os.environ['SITE_BUCKET']
PREFIX = os.environ['SSM_PREFIX'].rstrip('/') + '/candidates/'
# The candidates' htpasswd lines, for the profile server: it reads this one parameter, never the keys.
SHARED_USERS = os.environ['SSM_PREFIX'].rstrip('/') + '/shared/candidate-users'
TENANTS = os.environ.get('TENANTS', '').strip('"').split()
ME_DIR = os.environ.get('CTF_ME_DIR', '/var/www/ctf/me')
STATE_DIR = os.environ.get('CTF_STATE_DIR', '/var/lib/ctf')
PORT = int(os.environ.get('CTF_PORT', '8001'))
BASE = '/conquer-the-flag/api/'

MAX_JSON = 16 * 1024
MAX_SUMMARY = 200 * 1024
MAX_UPLOAD = 300 * 1024 * 1024          # one file; nginx allows the same
MAX_UPLOAD_TOTAL = 1024 * 1024 * 1024   # per candidate
MAX_EVENTS = 400

CANDIDATE = re.compile(r'c-[a-z][a-z0-9]{2,15}')
ADMIN = re.compile(r'admin-[12]')
ID = re.compile(r'[a-z][a-z0-9]{2,15}')
EMAIL = re.compile(r'[^@\s"<>]{1,64}@[^@\s"<>]{1,180}')
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
KEY = re.compile(r'[A-Za-z0-9_-]{20,400}')
HASH = re.compile(r'\$6\$[./A-Za-z0-9]{1,16}\$[./A-Za-z0-9]{86}')
FILENAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}')
EVENT_TYPES = {'copy', 'agent', 'workspace', 'flag'}
DETAIL = re.compile(r'[\w .:/()+-]{0,80}')

s3 = boto3.client('s3', region_name=REGION)
ssm = boto3.client('ssm', region_name=REGION)
lock = threading.Lock()


class Refuse(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# ---------------------------------------------------------------- storage

def get_object(key):
    try:
        return s3.get_object(Bucket=BUCKET, Key=key)['Body'].read()
    except ClientError as e:
        if e.response['Error']['Code'] in ('NoSuchKey', '404'):
            return None
        raise


def load_state(user):
    raw = get_object('state/%s.json' % user)
    state = json.loads(raw) if raw else {}
    state.setdefault('first_login', None)
    state.setdefault('last_login', None)
    state.setdefault('logins', 0)
    state.setdefault('events', [])
    return state


def record(user, kind, detail=''):
    """Append one event to the user's state. Serialised: the state is read, changed and written whole."""
    with lock:
        state = load_state(user)
        t = now()
        if kind == 'login':
            state['first_login'] = state['first_login'] or t
            state['last_login'] = t
            state['logins'] += 1
        state['events'] = (state['events'] + [{'t': t, 'type': kind, 'detail': detail}])[-MAX_EVENTS:]
        s3.put_object(Bucket=BUCKET, Key='state/%s.json' % user, Body=json.dumps(state).encode(),
                      ContentType='application/json')


def uploads_of(user):
    out, token = [], None
    while True:
        kw = {'Bucket': BUCKET, 'Prefix': 'uploads/%s/' % user}
        if token:
            kw['ContinuationToken'] = token
        page = s3.list_objects_v2(**kw)
        for o in page.get('Contents', []):
            out.append({'name': o['Key'].rsplit('/', 1)[1], 'size': o['Size'],
                        'time': o['LastModified'].strftime('%Y-%m-%dT%H:%M:%SZ')})
        token = page.get('NextContinuationToken')
        if not token:
            return sorted(out, key=lambda u: u['time'])


# ---------------------------------------------------------------- candidates (SSM)

def candidate_parameters():
    out, token = {}, None
    while True:
        kw = {'Path': PREFIX, 'WithDecryption': True}
        if token:
            kw['NextToken'] = token
        page = ssm.get_parameters_by_path(**kw)
        for p in page.get('Parameters', []):
            cid = p['Name'][len(PREFIX):]
            try:
                value = json.loads(p['Value'])
            except ValueError:
                continue
            if ID.fullmatch(cid) and isinstance(value, dict):
                out[cid] = value
        token = page.get('NextToken')
        if not token:
            return out


def crypt_sha512(password):
    p = subprocess.run(['openssl', 'passwd', '-6', '-stdin'], input=password, capture_output=True, text=True,
                       timeout=20, check=True)
    return p.stdout.strip()


def publish_users():
    """Write the current candidates' htpasswd lines where the profile server reads them."""
    today = now()[:10]
    lines = sorted('c-%s:%s' % (cid, v['htpasswd']) for cid, v in candidate_parameters().items()
                   if isinstance(v.get('htpasswd'), str) and HASH.fullmatch(v['htpasswd'])
                   and isinstance(v.get('expires'), str) and DATE.fullmatch(v['expires']) and v['expires'] >= today)
    if lines:
        ssm.put_parameter(Name=SHARED_USERS, Value='\n'.join(lines), Type='SecureString', Overwrite=True,
                          Tier='Intelligent-Tiering')
    else:
        try:
            ssm.delete_parameter(Name=SHARED_USERS)
        except ClientError as e:
            if e.response['Error']['Code'] != 'ParameterNotFound':
                raise


def publish_users_forever():
    """At start and every hour: also drops a candidate whose login expired."""
    while True:
        try:
            publish_users()
        except Exception as e:
            print('ctf: publishing the candidate users failed: %s' % type(e).__name__, flush=True)
        time.sleep(3600)


def reload_credentials():
    """systemd watches this file and reloads the nginx users and the candidates' key files."""
    with open(os.path.join(STATE_DIR, 'reload'), 'w') as f:
        f.write(now())


def save_candidate(body):
    cid = body.get('id')
    if not isinstance(cid, str) or not ID.fullmatch(cid):
        raise Refuse(400, 'id: 3 to 16 lowercase letters and digits, starting with a letter')
    current = candidate_parameters().get(cid)
    value = dict(current or {})
    for field, check, message in (
            ('email', lambda v: v == '' or EMAIL.fullmatch(v), 'email: not an address'),
            ('workspace', lambda v: v in TENANTS, 'workspace: one of ' + ', '.join(TENANTS)),
            ('expires', lambda v: DATE.fullmatch(v), 'expires: a date, YYYY-MM-DD'),
            ('anthropic_api_key', lambda v: v == '' or KEY.fullmatch(v), 'anthropic_api_key: unexpected characters or length'),
            ('openai_api_key', lambda v: v == '' or KEY.fullmatch(v), 'openai_api_key: unexpected characters or length')):
        if field in body and body[field] is not None:
            v = body[field]
            if not isinstance(v, str) or not check(v):
                raise Refuse(400, message)
            if v == '' and field != 'workspace' and field != 'expires':
                value.pop(field, None)
            else:
                value[field] = v
    if 'workspace' not in value or 'expires' not in value:
        raise Refuse(400, 'a new candidate needs a workspace and an expiry date')
    password = None
    if current is None or body.get('new_password') is True or 'htpasswd' not in value:
        password = secrets.token_urlsafe(24)
        value['htpasswd'] = crypt_sha512(password)
    ssm.put_parameter(Name=PREFIX + cid, Value=json.dumps(value), Type='SecureString', Overwrite=True)
    publish_users()
    reload_credentials()
    return {'id': cid, 'user': 'c-' + cid, 'created': current is None, 'password': password}


def list_candidates():
    rows = []
    for cid, value in sorted(candidate_parameters().items()):
        user = 'c-' + cid
        state = load_state(user)
        copies = [e for e in state['events'] if e['type'] == 'copy']
        summary = get_object('summary/%s.md' % user)
        rows.append({
            'id': cid, 'user': user, 'email': value.get('email', ''), 'workspace': value.get('workspace', ''),
            'expires': value.get('expires', ''),
            'anthropic_api_key': bool(value.get('anthropic_api_key')), 'openai_api_key': bool(value.get('openai_api_key')),
            'first_login': state['first_login'], 'last_login': state['last_login'], 'logins': state['logins'],
            'copies': len(copies), 'copied': sorted({e['detail'] for e in copies}),
            'events': state['events'][-100:],
            'summary_bytes': len(summary) if summary else 0,
            'uploads': uploads_of(user),
        })
    return rows


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = 'ctf'
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):   # nginx logs the request; never log bodies or headers here
        pass

    def send(self, status, body, content_type='application/json'):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def body(self, limit):
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            raise Refuse(411, 'Content-Length is required')
        if length < 0 or length > limit:
            self.close_connection = True
            raise Refuse(413, 'too large: the limit is %d bytes' % limit)
        return self.rfile.read(length)

    def json_body(self):
        try:
            value = json.loads(self.body(MAX_JSON) or b'{}')
        except ValueError:
            raise Refuse(400, 'the body is not JSON')
        if not isinstance(value, dict):
            raise Refuse(400, 'the body must be a JSON object')
        return value

    def handle_one(self, method):
        try:
            if self.client_address[0] != '127.0.0.1':
                raise Refuse(403, 'not through the proxy')
            user = self.headers.get('X-Ctf-User', '')
            path = self.path.split('?', 1)[0]
            if not path.startswith(BASE):
                raise Refuse(404, 'not found')
            route = path[len(BASE):]
            if ADMIN.fullmatch(user):
                self.admin(method, route)
            elif CANDIDATE.fullmatch(user):
                self.candidate(method, route, user)
            else:
                raise Refuse(403, 'this login has no access here')
        except Refuse as e:
            self.send(e.status, {'error': str(e)})
        except Exception as e:                      # never a traceback, never a value, to the client
            print('ctf: %s %s: %s' % (method, self.path.split('?', 1)[0], type(e).__name__), flush=True)
            self.close_connection = True
            self.send(500, {'error': 'the server could not do that; try again in a minute'})

    def do_GET(self):
        self.handle_one('GET')

    def do_POST(self):
        self.handle_one('POST')

    def do_PUT(self):
        self.handle_one('PUT')

    def do_DELETE(self):
        self.handle_one('DELETE')

    # ------------------------------------------------------------ a candidate

    def candidate(self, method, route, user):
        if method == 'GET' and route == 'me':
            try:
                with open(os.path.join(ME_DIR, user + '.json')) as f:
                    me = json.load(f)
            except OSError:
                raise Refuse(404, 'this login has no candidate page yet; a new one takes up to 5 minutes')
            record(user, 'login')
            summary = get_object('summary/%s.md' % user)
            me['summary'] = summary.decode() if summary else ''
            me['uploads'] = uploads_of(user)
            return self.send(200, me)
        if method == 'POST' and route == 'event':
            body = self.json_body()
            kind, detail = body.get('type'), body.get('detail', '')
            if kind not in EVENT_TYPES or not isinstance(detail, str) or not DETAIL.fullmatch(detail):
                raise Refuse(400, 'unknown event')
            record(user, kind, detail)
            return self.send(200, {'ok': True})
        if method == 'PUT' and route == 'summary':
            data = self.body(MAX_SUMMARY)
            try:
                data.decode('utf-8')
            except UnicodeDecodeError:
                raise Refuse(400, 'the summary must be UTF-8 text')
            s3.put_object(Bucket=BUCKET, Key='summary/%s.md' % user, Body=data, ContentType='text/markdown; charset=utf-8')
            record(user, 'summary', '%d bytes' % len(data))
            return self.send(200, {'ok': True, 'bytes': len(data), 'saved': now()})
        if method == 'PUT' and route.startswith('upload/'):
            name = route[len('upload/'):]
            if not FILENAME.fullmatch(name):
                raise Refuse(400, 'file name: letters, digits, dot, dash and underscore, up to 100 characters')
            try:
                length = int(self.headers.get('Content-Length', ''))
            except ValueError:
                raise Refuse(411, 'Content-Length is required')
            if length <= 0 or length > MAX_UPLOAD:
                self.close_connection = True
                raise Refuse(413, 'one file can be up to %d MB' % (MAX_UPLOAD // 2**20))
            if sum(u['size'] for u in uploads_of(user)) + length > MAX_UPLOAD_TOTAL:
                self.close_connection = True
                raise Refuse(413, 'your uploads would exceed %d MB in total' % (MAX_UPLOAD_TOTAL // 2**20))
            stored = '%s-%s' % (datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ'), name)
            spool = os.path.join(STATE_DIR, 'spool', '%s-%s' % (user, secrets.token_hex(8)))
            try:
                with open(spool, 'wb') as f:
                    left = length
                    while left:
                        chunk = self.rfile.read(min(left, 1 << 20))
                        if not chunk:
                            raise Refuse(400, 'the upload ended early')
                        f.write(chunk)
                        left -= len(chunk)
                s3.upload_file(spool, BUCKET, 'uploads/%s/%s' % (user, stored))
            finally:
                try:
                    os.unlink(spool)
                except OSError:
                    pass
            record(user, 'upload', '%s (%d bytes)' % (name[:50], length))
            return self.send(200, {'ok': True, 'name': stored, 'size': length, 'uploads': uploads_of(user)})
        raise Refuse(404, 'not found')

    # ------------------------------------------------------------ a manager

    def admin(self, method, route):
        if method == 'GET' and route == 'me':
            raise Refuse(404, 'this is a manager login: use the manage page')
        if method == 'GET' and route == 'admin/candidates':
            return self.send(200, {'candidates': list_candidates(), 'workspaces': TENANTS, 'now': now()})
        if method == 'POST' and route == 'admin/candidates':
            return self.send(200, save_candidate(self.json_body()))
        m = re.fullmatch(r'admin/candidates/([a-z][a-z0-9]{2,15})', route)
        if method == 'DELETE' and m:
            try:
                ssm.delete_parameter(Name=PREFIX + m.group(1))
            except ClientError as e:
                if e.response['Error']['Code'] != 'ParameterNotFound':
                    raise
            publish_users()
            reload_credentials()
            return self.send(200, {'ok': True})
        m = re.fullmatch(r'admin/summary/([a-z][a-z0-9]{2,15})', route)
        if method == 'GET' and m:
            return self.send(200, get_object('summary/c-%s.md' % m.group(1)) or b'', 'text/plain; charset=utf-8')
        m = re.fullmatch(r'admin/upload/([a-z][a-z0-9]{2,15})/([A-Za-z0-9][A-Za-z0-9._-]{0,120})', route)
        if method == 'GET' and m:
            key = 'uploads/c-%s/%s' % (m.group(1), m.group(2))
            url = s3.generate_presigned_url('get_object', Params={
                'Bucket': BUCKET, 'Key': key, 'ResponseContentDisposition': 'attachment; filename="%s"' % m.group(2)},
                ExpiresIn=300)
            return self.send(200, {'url': url})
        raise Refuse(404, 'not found')


if __name__ == '__main__':
    os.makedirs(os.path.join(STATE_DIR, 'spool'), exist_ok=True)
    for leftover in os.listdir(os.path.join(STATE_DIR, 'spool')):
        os.unlink(os.path.join(STATE_DIR, 'spool', leftover))
    threading.Thread(target=publish_users_forever, daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
