#!/usr/bin/env python3
"""The API behind the exercise page ("Conquer the Flag").

Listens on 127.0.0.1 only. nginx authenticates every request (HTTP basic auth) and names the user in
X-Ctf-User; a request without that header, or not from this machine, is refused.

A candidate (user c-<id>) can read their own keys, save an executive summary, upload agent transcripts,
and have page events recorded. A manager (user admin-1 or admin-2) can list, add, change and remove
candidates and read what they did. State lives in the site bucket:

    state/<user>.json     first and last sign-in, events
    summary/<user>.md     the executive summary of challenge 1 (summary/<user>.2.md: challenge 2, the bonus)
    uploads/<user>/...    uploaded transcripts of challenge 1 (uploads/<user>.2/...: challenge 2)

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
import urllib.error
import urllib.parse
import urllib.request
import base64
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
# The two servers a candidate's agent talks to. The live panel calls them with the candidate's own login.
TOPDOWN_URL = os.environ.get('CTF_TOPDOWN_URL') or 'https://%s/mcp' % os.environ.get('HOST_NAME', 'localhost')
PYROSCOPE_URL = os.environ.get('CTF_PYROSCOPE_URL', 'https://pyroscope.cto.redislabs.com')
BASELINE_EXPERIMENT = os.environ.get('CTF_BASELINE_EXPERIMENT', 'baseline-2026-12-02')
# An OpenAI admin key (read access to usage), for the manager's Spend column. Optional.
ADMIN_KEY_PARAMETER = os.environ['SSM_PREFIX'].rstrip('/') + '/openai-admin-key'
SPEND_DAYS = 30
SERVICES = {'hdr': 'hdr-bench', 'ffc': 'ffc-bench', 'tdigest': 'tdigest-bench'}
PROFILE_TYPE = 'process_cpu:cpu:nanoseconds:cpu:nanoseconds'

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
PROJECT = re.compile(r'proj_[A-Za-z0-9_-]{6,60}')
HASH = re.compile(r'\$6\$[./A-Za-z0-9]{1,16}\$[./A-Za-z0-9]{86}')
REPO = re.compile(r'https://[^\s"<>\\]{4,300}')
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
    state.setdefault('repo', '')
    state.setdefault('repo2', '')
    return state


# Two submissions per candidate: challenge 1 (required) and challenge 2 (the bonus). Challenge 1 keeps the
# names it always had; challenge 2 has the suffix '2' in routes and state, and '.2' in object keys.
def summary_key(user, slot=''):
    return 'summary/%s%s.md' % (user, '.2' if slot else '')


def uploads_prefix(user, slot=''):
    return 'uploads/%s%s/' % (user, '.2' if slot else '')


def record(user, kind, detail='', repo=None, slot=''):
    """Append one event to the user's state. Serialised: the state is read, changed and written whole."""
    with lock:
        state = load_state(user)
        t = now()
        if repo is not None:
            state['repo' + slot] = repo
        if kind == 'login':
            state['first_login'] = state['first_login'] or t
            state['last_login'] = t
            state['logins'] += 1
        state['events'] = (state['events'] + [{'t': t, 'type': kind, 'detail': detail}])[-MAX_EVENTS:]
        s3.put_object(Bucket=BUCKET, Key='state/%s.json' % user, Body=json.dumps(state).encode(),
                      ContentType='application/json')


def uploads_of(user, slot=''):
    out, token = [], None
    while True:
        kw = {'Bucket': BUCKET, 'Prefix': uploads_prefix(user, slot)}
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
            ('openai_api_key', lambda v: v == '' or KEY.fullmatch(v), 'openai_api_key: unexpected characters or length'),
            ('openai_project_id', lambda v: v == '' or PROJECT.fullmatch(v), 'openai_project_id: looks like proj_...')):
        if field in body and body[field] is not None:
            v = body[field]
            if not isinstance(v, str) or not check(v):
                raise Refuse(400, message)
            if v == '' and field != 'workspace' and field != 'expires':
                value.pop(field, None)
            else:
                value[field] = v
    # No workspace is assigned any more: the candidate picks on the page. One is still stored, because the
    # credential loader on the server accepts only candidates that name one.
    if value.get('workspace') not in TENANTS and TENANTS:
        value['workspace'] = TENANTS[0]
    if 'expires' not in value:
        raise Refuse(400, 'a new candidate needs an expiry date')
    password = None
    if current is None or body.get('new_password') is True or 'htpasswd' not in value:
        password = secrets.token_urlsafe(24)
        value['htpasswd'] = crypt_sha512(password)
    ssm.put_parameter(Name=PREFIX + cid, Value=json.dumps(value), Type='SecureString', Overwrite=True)
    publish_users()
    reload_credentials()
    return {'id': cid, 'user': 'c-' + cid, 'created': current is None, 'password': password}


_spend = {'at': 0.0, 'by_project': {}, 'note': ''}


def spend_by_project():
    """USD spent per OpenAI project over the last SPEND_DAYS days, from OpenAI's costs API. Cached 5 minutes."""
    if time.time() - _spend['at'] < 300:
        return _spend['by_project'], _spend['note']
    by_project, note = {}, ''
    try:
        key = ssm.get_parameter(Name=ADMIN_KEY_PARAMETER, WithDecryption=True)['Parameter']['Value'].strip()
        page, start = None, int(time.time()) - SPEND_DAYS * 86400
        for _ in range(20):
            url = 'https://api.openai.com/v1/organization/costs?start_time=%d&group_by=project_id&limit=%d%s' % (
                start, SPEND_DAYS + 1, '&page=' + urllib.parse.quote(page) if page else '')
            with NO_REDIRECT.open(urllib.request.Request(url, headers={'Authorization': 'Bearer ' + key}), timeout=25) as r:
                data = json.loads(r.read())
            for bucket in data.get('data', []):
                for item in bucket.get('results', []):
                    pid = item.get('project_id')
                    if pid:
                        by_project[pid] = by_project.get(pid, 0.0) + float((item.get('amount') or {}).get('value') or 0)
            page = data.get('next_page')
            if not data.get('has_more') or not page:
                break
    except ClientError as e:
        note = ('No OpenAI admin key is stored, so spend is not shown.' if e.response['Error']['Code'] == 'ParameterNotFound'
                else 'The OpenAI admin key could not be read.')
    except urllib.error.HTTPError as e:
        note = 'OpenAI answered HTTP %d to the admin key, so spend is not shown.' % e.code
    except Exception as e:
        print('ctf: spend: %s' % type(e).__name__, flush=True)
        note = 'OpenAI could not be reached, so spend is not shown.'
    _spend.update(at=time.time(), by_project=by_project, note=note)
    return by_project, note


def list_candidates():
    rows = []
    spend, _ = spend_by_project()
    for cid, value in sorted(candidate_parameters().items()):
        user = 'c-' + cid
        state = load_state(user)
        copies = [e for e in state['events'] if e['type'] == 'copy']
        summary = get_object(summary_key(user))
        summary2 = get_object(summary_key(user, '2'))
        rows.append({
            'id': cid, 'user': user, 'email': value.get('email', ''), 'workspace': value.get('workspace', ''),
            'expires': value.get('expires', ''),
            'anthropic_api_key': bool(value.get('anthropic_api_key')), 'openai_api_key': bool(value.get('openai_api_key')),
            'openai_project_id': value.get('openai_project_id', ''),
            'spend_usd': (round(spend.get(value['openai_project_id'], 0.0), 2)
                          if value.get('openai_project_id') and not _spend['note'] else None),
            'repo': state['repo'],
            'first_login': state['first_login'], 'last_login': state['last_login'], 'logins': state['logins'],
            'copies': len(copies), 'copied': sorted({e['detail'] for e in copies}),
            'events': state['events'][-100:],
            'summary_bytes': len(summary) if summary else 0,
            'uploads': uploads_of(user),
            'repo2': state['repo2'],
            'summary2_bytes': len(summary2) if summary2 else 0,
            'uploads2': uploads_of(user, '2'),
        })
    return rows


# ---------------------------------------------------------------- live data, with the candidate's login

def call(url, auth, body, headers=None, timeout=25):
    """POST JSON as the candidate; returns (response headers, body text). Never follows a redirect."""
    h = {'Authorization': auth, 'Content-Type': 'application/json'}
    h.update(headers or {})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method='POST')
    with NO_REDIRECT.open(req, timeout=timeout) as r:
        return r.headers, r.read().decode('utf-8', 'replace')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


NO_REDIRECT = urllib.request.build_opener(_NoRedirect)


def mcp_text(body):
    """The text of a tool result from a streamable-HTTP answer (one SSE message, or plain JSON)."""
    for line in body.splitlines():
        if line.startswith('data:'):
            body = line[5:].strip()
            break
    result = json.loads(body).get('result', {})
    return '\n'.join(c.get('text', '') for c in result.get('content', []) if c.get('type') == 'text')


def topdown_live(auth, workspace):
    """What an agent gets from the shared top-down server: the baseline runs, and one run's funnel."""
    accept = {'Accept': 'application/json, text/event-stream'}
    headers, _ = call(TOPDOWN_URL, auth, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
        'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'conquer-the-flag', 'version': '1'}}}, accept)
    session = dict(accept)
    if headers.get('Mcp-Session-Id'):
        session['Mcp-Session-Id'] = headers['Mcp-Session-Id']
    call(TOPDOWN_URL, auth, {'jsonrpc': '2.0', 'method': 'notifications/initialized'}, session)

    def tool(name, arguments, n):
        return mcp_text(call(TOPDOWN_URL, auth, {'jsonrpc': '2.0', 'id': n, 'method': 'tools/call',
                                                 'params': {'name': name, 'arguments': arguments}}, session)[1])
    tools = json.loads(next((l[5:] for l in call(TOPDOWN_URL, auth, {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/list'},
                                                 session)[1].splitlines() if l.startswith('data:')), '{}'))
    names = [t.get('name', '') for t in tools.get('result', {}).get('tools', [])]
    list_args = {'last_hours': 24 * 90, 'labels': {'experiment': BASELINE_EXPERIMENT, 'tenant': workspace}}
    runs = tool('list_profiling_runs', list_args, 2)
    out = {'list_call': {'tool': 'list_profiling_runs', 'arguments': list_args}, 'runs': runs[:4000], 'tools': names}
    m = re.search(r'^\s*([0-9a-f]{8}-[0-9a-f-]{27})\s*\|', runs, re.M)
    if m:
        funnel_args = {'run_id': m.group(1), 'level': 1}
        out['funnel_call'] = {'tool': 'get_funnel', 'arguments': funnel_args}
        out['funnel'] = tool('get_funnel', funnel_args, 3)[:4000]
    try:
        req = urllib.request.Request(TOPDOWN_URL, headers=dict(session, Authorization=auth), method='DELETE')
        NO_REDIRECT.open(req, timeout=10).close()
    except Exception:
        pass
    return out


def profile_live(auth, workspace):
    """The reference CPU profile of the candidate's workspace, as a flame graph, from the profile server."""
    service = SERVICES.get(workspace)
    if not service:
        raise Refuse(400, 'no reference profile for this workspace')
    end = int(time.time() * 1000)
    url = PYROSCOPE_URL + '/querier.v1.QuerierService/SelectMergeStacktraces'
    selector = '{service_name="%s"}' % service
    for days in (30, 7, 1):
        body = {'profileTypeID': PROFILE_TYPE, 'labelSelector': selector, 'start': end - days * 86400000, 'end': end,
                'maxNodes': 512}
        try:
            data = json.loads(call(url, auth, body, {'X-Scope-OrgID': workspace}, timeout=40)[1])
            break
        except urllib.error.HTTPError as e:
            if days == 1 or 'max_query_length' not in e.read().decode('utf-8', 'replace'):
                raise
    graph = data.get('flamegraph') or {}
    levels = [[int(v) for v in level.get('values', [])] for level in graph.get('levels', [])][:60]
    return {'tenant': workspace, 'selector': selector, 'days': days, 'names': graph.get('names', []), 'levels': levels,
            'total': int(graph.get('total', 0) or 0)}


def get(url, headers, timeout=20):
    with NO_REDIRECT.open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return r.status, r.read(2000).decode('utf-8', 'replace')


def check(name, fn):
    """One connection check: fn returns the detail to show, or raises."""
    try:
        return {'name': name, 'ok': True, 'detail': fn()}
    except urllib.error.HTTPError as e:
        return {'name': name, 'ok': False, 'detail': 'HTTP %d' % e.code}
    except Refuse as e:
        return {'name': name, 'ok': False, 'detail': str(e)}
    except Exception as e:
        print('ctf: check %s: %s' % (name, type(e).__name__), flush=True)
        return {'name': name, 'ok': False, 'detail': 'could not be reached'}


def connection_checks(user, auth, workspace, openai_key, out):
    """Every remote thing the candidate's agent depends on, tried with the candidate's own credentials."""
    def topdown():
        if 'error' in out['topdown']:
            raise Refuse(502, out['topdown']['error'])
        return 'signed in, %d tools offered' % len(out['topdown'].get('tools', []))

    def push_login():
        # The path the workspace client asks before it pushes. 200 or 404 both mean the login was accepted.
        try:
            get(PYROSCOPE_URL + '/ready', {'Authorization': auth})
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        return 'your login may push; pushes land in your private space'

    def own_space():
        end = int(time.time() * 1000)
        r = json.loads(call(PYROSCOPE_URL + '/querier.v1.QuerierService/LabelNames', auth,
                            {'start': end - 86400000, 'end': end}, {'X-Scope-OrgID': user})[1])
        return 'readable; %s' % ('it holds profiles' if r.get('names') else 'empty until you push a profile')

    def reference():
        if 'error' in out['profile']:
            raise Refuse(502, out['profile']['error'])
        return 'readable, %d functions in the %s profile' % (len(out['profile'].get('names', [])), workspace)

    def openai():
        if not openai_key:
            raise Refuse(404, 'no key is attached to your login yet')
        get('https://api.openai.com/v1/models', {'Authorization': 'Bearer ' + openai_key})
        return 'accepted by OpenAI'

    return [check('Shared top-down server (topdown-shared)', topdown),
            check('Profile server (pyroscope): push access', push_login),
            check('Profile server: your private space', own_space),
            check('Profile server: our reference profiles', reference),
            check('OpenAI API key', openai)]


def live(user, password, workspace, openai_key=''):
    auth = 'Basic ' + base64.b64encode(('%s:%s' % (user, password)).encode()).decode()
    out = {}
    for key, fn in (('topdown', topdown_live), ('profile', profile_live)):
        try:
            out[key] = fn(auth, workspace)
        except Refuse as e:
            out[key] = {'error': str(e)}
        except urllib.error.HTTPError as e:
            out[key] = {'error': 'the server answered HTTP %d to your login' % e.code}
        except Exception as e:
            print('ctf: live %s: %s' % (key, type(e).__name__), flush=True)
            out[key] = {'error': 'the server could not be reached'}
    out['checks'] = connection_checks(user, auth, workspace, openai_key, out)
    return out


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
            state = load_state(user)
            for slot in ('', '2'):
                summary = get_object(summary_key(user, slot))
                me['summary' + slot] = summary.decode() if summary else ''
                me['uploads' + slot] = uploads_of(user, slot)
                me['repo' + slot] = state['repo' + slot]
            return self.send(200, me)
        if method == 'POST' and route == 'live':
            # The candidate's own password, sent again in the body: this service never sees the one nginx
            # checked. It is used for these two calls and kept nowhere.
            body = self.json_body()
            password = body.get('password')
            if not isinstance(password, str) or not 1 <= len(password) <= 200:
                raise Refuse(400, 'send your password to load the live data')
            try:
                with open(os.path.join(ME_DIR, user + '.json')) as f:
                    me = json.load(f)
            except OSError:
                raise Refuse(404, 'this login has no candidate page yet')
            # Not recorded as an event: the panel reloads on every workspace switch, and the event list is capped.
            workspace = body.get('workspace') if body.get('workspace') in TENANTS else me.get('workspace', '')
            return self.send(200, live(user, password, workspace, me.get('openai_api_key', '')))
        if method == 'POST' and route == 'event':
            body = self.json_body()
            kind, detail = body.get('type'), body.get('detail', '')
            if kind not in EVENT_TYPES or not isinstance(detail, str) or not DETAIL.fullmatch(detail):
                raise Refuse(400, 'unknown event')
            record(user, kind, detail)
            return self.send(200, {'ok': True})
        m = re.fullmatch(r'(repo|summary)(2?)', route) or re.fullmatch(r'(upload)(2?)/(.*)', route)
        slot = m.group(2) if m else ''
        if method == 'PUT' and m and m.group(1) == 'repo':
            url = self.json_body().get('url')
            if not isinstance(url, str) or not (url == '' or REPO.fullmatch(url)):
                raise Refuse(400, 'the link must start with https:// and have no spaces')
            record(user, 'repo' + slot, 'saved' if url else 'cleared', repo=url, slot=slot)
            return self.send(200, {'ok': True})
        if method == 'PUT' and m and m.group(1) == 'summary':
            data = self.body(MAX_SUMMARY)
            try:
                data.decode('utf-8')
            except UnicodeDecodeError:
                raise Refuse(400, 'the summary must be UTF-8 text')
            s3.put_object(Bucket=BUCKET, Key=summary_key(user, slot), Body=data, ContentType='text/markdown; charset=utf-8')
            record(user, 'summary' + slot, '%d bytes' % len(data))
            return self.send(200, {'ok': True, 'bytes': len(data), 'saved': now()})
        if method == 'PUT' and m and m.group(1) == 'upload':
            name = m.group(3)
            if not FILENAME.fullmatch(name):
                raise Refuse(400, 'file name: letters, digits, dot, dash and underscore, up to 100 characters')
            try:
                length = int(self.headers.get('Content-Length', ''))
            except ValueError:
                raise Refuse(411, 'Content-Length is required')
            if length <= 0 or length > MAX_UPLOAD:
                self.close_connection = True
                raise Refuse(413, 'one file can be up to %d MB' % (MAX_UPLOAD // 2**20))
            if sum(u['size'] for u in uploads_of(user) + uploads_of(user, '2')) + length > MAX_UPLOAD_TOTAL:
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
                s3.upload_file(spool, BUCKET, uploads_prefix(user, slot) + stored)
            finally:
                try:
                    os.unlink(spool)
                except OSError:
                    pass
            record(user, 'upload' + slot, '%s (%d bytes)' % (name[:50], length))
            return self.send(200, {'ok': True, 'name': stored, 'size': length, 'uploads': uploads_of(user, slot)})
        raise Refuse(404, 'not found')

    # ------------------------------------------------------------ a manager

    def admin(self, method, route):
        if method == 'GET' and route == 'me':
            raise Refuse(404, 'this is a manager login: use the manage page')
        if method == 'GET' and route == 'admin/candidates':
            rows = list_candidates()
            return self.send(200, {'candidates': rows, 'workspaces': TENANTS, 'now': now(),
                                   'spend_days': SPEND_DAYS, 'spend_note': _spend['note']})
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
        m = re.fullmatch(r'admin/summary(2?)/([a-z][a-z0-9]{2,15})', route)
        if method == 'GET' and m:
            return self.send(200, get_object(summary_key('c-' + m.group(2), m.group(1))) or b'', 'text/plain; charset=utf-8')
        m = re.fullmatch(r'admin/upload(2?)/([a-z][a-z0-9]{2,15})/([A-Za-z0-9][A-Za-z0-9._-]{0,120})', route)
        if method == 'GET' and m:
            key = uploads_prefix('c-' + m.group(2), m.group(1)) + m.group(3)
            url = s3.generate_presigned_url('get_object', Params={
                'Bucket': BUCKET, 'Key': key, 'ResponseContentDisposition': 'attachment; filename="%s"' % m.group(3)},
                ExpiresIn=300)
            return self.send(200, {'url': url})
        raise Refuse(404, 'not found')


if __name__ == '__main__':
    os.makedirs(os.path.join(STATE_DIR, 'spool'), exist_ok=True)
    for leftover in os.listdir(os.path.join(STATE_DIR, 'spool')):
        os.unlink(os.path.join(STATE_DIR, 'spool', leftover))
    threading.Thread(target=publish_users_forever, daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
