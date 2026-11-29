"""FPL login order: cached token, then refresh-token grant (no browser,
no reCAPTCHA), then the browser form. Network and browser are faked."""
import json
import os
import stat
from unittest.mock import MagicMock, patch

import pytest
import requests

from services import fpl_submission as fs
from services.fpl_submission import FPLSubmissionClient


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, 'BROWSER_STATE_DIR', tmp_path)
    monkeypatch.setenv('FPL_USER_NAME', 'u@example.invalid')
    monkeypatch.setenv('FPL_PASSWORD', 'pw')
    return tmp_path


@pytest.fixture
def client(state_dir):
    c = FPLSubmissionClient(dry_run=True)
    c.team_id = 1
    return c


def write_state(d, **kw):
    state = {'cookies': [{'name': 'c', 'value': 'v', 'domain': '.x', 'path': '/'}],
             'saved_at': 0, **kw}
    (d / 'session.json').write_text(json.dumps(state))


def read_state(d):
    return json.loads((d / 'session.json').read_text())


def resp(status, body):
    r = MagicMock()
    r.status_code = status
    r.ok = status == 200
    if isinstance(body, Exception):
        r.json.side_effect = body
    else:
        r.json.return_value = body
    return r


def me_ok_for(*good_tokens):
    """Fake session.get for /me/: 200 + player only for good tokens."""
    def get(url, headers=None, timeout=None):
        tok = (headers or {}).get('Authorization', '').removeprefix('Bearer ')
        if tok in good_tokens:
            return resp(200, {'player': {'id': 7}})
        return resp(401, {})
    return get


def test_cached_token_used_first(client, state_dir):
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    with patch.object(client.session, 'get', side_effect=me_ok_for('AT0')), \
         patch.object(fs.requests, 'post') as post, \
         patch.object(client, '_login_via_browser') as browser:
        assert client.login()
    assert client.login_method == 'cached'
    post.assert_not_called()
    browser.assert_not_called()


def test_refresh_grant_skips_browser_and_persists_rotation(client, state_dir):
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    token_resp = resp(200, {'access_token': 'AT1', 'refresh_token': 'RT1',
                            'expires_in': 3600, 'token_type': 'Bearer'})
    with patch.object(client.session, 'get', side_effect=me_ok_for('AT1')), \
         patch.object(fs.requests, 'post', return_value=token_resp) as post, \
         patch.object(client, '_login_via_browser') as browser:
        assert client.login()
    assert client.login_method == 'refresh'
    assert client.access_token == 'AT1'
    browser.assert_not_called()
    sent = post.call_args.kwargs['data']
    assert sent == {'grant_type': 'refresh_token', 'refresh_token': 'RT0',
                    'client_id': fs.OIDC_CLIENT_ID}
    assert post.call_args.args[0] == fs.OIDC_TOKEN_URL
    st = read_state(state_dir)
    assert st['refresh_token'] == 'RT1' and st['access_token'] == 'AT1'
    assert st['cookies'][0]['name'] == 'c'          # cookies kept
    mode = stat.S_IMODE(os.stat(state_dir / 'session.json').st_mode)
    assert mode == 0o600


def test_rotation_saved_even_if_fpl_rejects_new_token(client, state_dir):
    """Once PingOne has rotated the token the old one is spent: the new
    one must be on disk before /me/ is consulted."""
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    token_resp = resp(200, {'access_token': 'AT1', 'refresh_token': 'RT1'})
    with patch.object(client.session, 'get', side_effect=me_ok_for()), \
         patch.object(fs.requests, 'post', return_value=token_resp), \
         patch.object(client, '_login_via_browser', return_value=True) as browser:
        assert client.login()
    browser.assert_called_once()
    assert client.login_method == 'browser'
    assert read_state(state_dir)['refresh_token'] == 'RT1'


def test_refresh_without_rotation_keeps_old_token(client, state_dir):
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    with patch.object(client.session, 'get', side_effect=me_ok_for('AT1')), \
         patch.object(fs.requests, 'post',
                      return_value=resp(200, {'access_token': 'AT1'})):
        assert client.login()
    assert read_state(state_dir)['refresh_token'] == 'RT0'


def test_invalid_grant_drops_token_then_browser(client, state_dir):
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    bad = resp(400, {'error': 'invalid_grant'})
    with patch.object(client.session, 'get', side_effect=me_ok_for()), \
         patch.object(fs.requests, 'post', return_value=bad), \
         patch.object(client, '_login_via_browser', return_value=True) as browser:
        assert client.login()
    browser.assert_called_once()
    assert 'refresh_token' not in read_state(state_dir)


@pytest.mark.parametrize('failure', [
    requests.ConnectionError('down'),
    resp(503, ValueError('not json')),
    resp(400, {'error': 'invalid_request'}),
    resp(200, {'token_type': 'Bearer'}),            # no access_token
    resp(200, ['not', 'a', 'dict']),
])
def test_transient_refresh_failures_keep_token_and_fall_back(client, state_dir, failure):
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    kw = ({'side_effect': failure} if isinstance(failure, Exception)
          else {'return_value': failure})
    with patch.object(client.session, 'get', side_effect=me_ok_for()), \
         patch.object(fs.requests, 'post', **kw), \
         patch.object(client, '_login_via_browser', return_value=True) as browser:
        assert client.login()
    browser.assert_called_once()
    assert read_state(state_dir)['refresh_token'] == 'RT0'


def test_no_state_file_goes_straight_to_browser(client, state_dir):
    with patch.object(fs.requests, 'post') as post, \
         patch.object(client, '_login_via_browser', return_value=True) as browser:
        assert client.login()
    post.assert_not_called()
    browser.assert_called_once()


def test_corrupt_state_file_goes_to_browser(client, state_dir):
    (state_dir / 'session.json').write_text('{not json')
    with patch.object(fs.requests, 'post') as post, \
         patch.object(client, '_login_via_browser', return_value=False):
        assert not client.login()
    post.assert_not_called()
    assert client.login_method is None


def test_save_session_keeps_refresh_token(client, state_dir):
    client._save_session([{'name': 'a', 'value': 'b'}], 'AT', 'RT', 1234.5)
    st = read_state(state_dir)
    assert st['access_token'] == 'AT' and st['refresh_token'] == 'RT'
    assert st['expires_at'] == 1234
    client._save_session([], 'AT2')                 # form gave no refresh
    assert 'refresh_token' not in read_state(state_dir)


def test_failed_save_does_not_fail_refresh_login(client, state_dir):
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    with patch.object(client.session, 'get', side_effect=me_ok_for('AT1')), \
         patch.object(fs.requests, 'post', return_value=resp(
             200, {'access_token': 'AT1', 'refresh_token': 'RT1'})), \
         patch.object(client, '_write_state', side_effect=OSError('disk full')):
        assert client.login()
    assert client.login_method == 'refresh'


def test_tokens_never_logged(client, state_dir, caplog):
    write_state(state_dir, access_token='SECRET-AT', refresh_token='SECRET-RT')
    caplog.set_level('DEBUG')
    with patch.object(client.session, 'get', side_effect=me_ok_for('SECRET-NEW')), \
         patch.object(fs.requests, 'post', return_value=resp(
             200, {'access_token': 'SECRET-NEW', 'refresh_token': 'SECRET-RT2'})), \
         patch.object(fs.logger, 'info') as info, \
         patch.object(fs.logger, 'warning') as warn, \
         patch.object(fs.logger, 'debug') as dbg:
        assert client.login()
    logged = ' '.join(str(c) for m in (info, warn, dbg) for c in m.call_args_list)
    assert 'SECRET' not in logged


def _hold_lock(state_dir):
    import fcntl
    holder = open(state_dir / '.session.lock', 'a')
    fcntl.flock(holder, fcntl.LOCK_EX)
    return holder


def test_lock_timeout_still_uses_cached_token(client, state_dir, monkeypatch):
    monkeypatch.setattr(fs, 'STATE_LOCK_TIMEOUT', 0)
    holder = _hold_lock(state_dir)
    try:
        write_state(state_dir, access_token='AT0')
        with patch.object(client.session, 'get', side_effect=me_ok_for('AT0')):
            assert client.login()
        assert client.login_method == 'cached'
    finally:
        holder.close()


def test_lock_timeout_never_spends_refresh_token(client, state_dir, monkeypatch):
    """Another process owns session.json: no refresh grant, no rewrite;
    a browser login may run but must not save."""
    monkeypatch.setattr(fs, 'STATE_LOCK_TIMEOUT', 0)
    holder = _hold_lock(state_dir)
    try:
        write_state(state_dir, access_token='AT0', refresh_token='RT0')
        before = (state_dir / 'session.json').read_text()
        with patch.object(client.session, 'get', side_effect=me_ok_for()), \
             patch.object(fs.requests, 'post') as post, \
             patch.object(client, '_login_via_browser', return_value=True) as browser:
            assert client.login()
        post.assert_not_called()
        assert browser.call_args.kwargs == {'save': False}
        assert (state_dir / 'session.json').read_text() == before
    finally:
        holder.close()


def test_missing_password_does_not_block_saved_session(state_dir, monkeypatch):
    monkeypatch.setenv('FPL_PASSWORD', '')
    c = FPLSubmissionClient(dry_run=True)
    c.team_id = 1
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    with patch.object(c.session, 'get', side_effect=me_ok_for('AT1')), \
         patch.object(fs.requests, 'post', return_value=resp(
             200, {'access_token': 'AT1', 'refresh_token': 'RT1'})):
        assert c.login()
    assert c.login_method == 'refresh'


def test_missing_password_and_no_session_fails_before_browser(state_dir, monkeypatch):
    monkeypatch.setenv('FPL_PASSWORD', '')
    c = FPLSubmissionClient(dry_run=True)
    c.team_id = 1
    with patch.object(c, '_login_via_browser') as browser:
        assert not c.login()
    browser.assert_not_called()


def test_save_failure_is_flagged_after_retry(client, state_dir):
    write_state(state_dir, access_token='AT0', refresh_token='RT0')
    with patch.object(client.session, 'get', side_effect=me_ok_for('AT1')), \
         patch.object(fs.requests, 'post', return_value=resp(
             200, {'access_token': 'AT1', 'refresh_token': 'RT1'})), \
         patch.object(client, '_write_state', side_effect=OSError('disk full')) as w:
        assert client.login()
    assert w.call_count == 2
    assert client.state_save_failed


class TestKeepalive:
    def _run(self, ok, method, save_failed=False, crash=None):
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location(
            'keepalive', Path(fs.project_root) / 'scripts' / 'fpl_session_keepalive.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fake = MagicMock()
        fake.login.return_value = ok
        if crash:
            fake.login.side_effect = crash
        fake.login_method = method
        fake.state_save_failed = save_failed
        with patch.object(mod, 'FPLSubmissionClient', return_value=fake), \
             patch.object(mod, 'next_deadline', return_value='GW13 deadline X'), \
             patch.object(mod.ntfy, 'send') as send:
            rc = mod.main()
        return rc, send

    def test_ok_via_refresh_is_silent(self):
        rc, send = self._run(True, 'refresh')
        assert rc == 0
        send.assert_not_called()

    def test_ok_via_browser_sends_low_note(self):
        rc, send = self._run(True, 'browser')
        assert rc == 0
        assert send.call_args.kwargs['priority'] == 'low'

    def test_failure_alerts_high_and_exits_2(self):
        rc, send = self._run(False, None)
        assert rc == 2
        assert send.call_args.kwargs['priority'] == 'high'
        assert 'GW13 deadline X' in send.call_args.args[0]


class TestKeepaliveFailures(TestKeepalive):
    def test_lost_token_alerts_high(self):
        rc, send = self._run(True, 'refresh', save_failed=True)
        assert rc == 2
        assert send.call_count == 1
        assert send.call_args.kwargs['priority'] == 'high'

    def test_crash_propagates_for_onfailure(self):
        with pytest.raises(RuntimeError):
            self._run(False, None, crash=RuntimeError('boom'))

    def test_unsaved_browser_login_is_a_low_note_not_saved_claim(self):
        rc, send = self._run(True, 'browser-unsaved')
        assert rc == 0
        assert send.call_args.kwargs['priority'] == 'low'
        assert 'not saved' in send.call_args.args[0]


def test_keepalive_unit_alerts_once():
    """OnFailure covers crashes/timeouts/kills; exit 2 (already alerted)
    counts as success so OnFailure doesn't duplicate it."""
    from pathlib import Path
    unit = (Path(fs.project_root) / 'config' / 'systemd' /
            'ron-session-keepalive.service').read_text()
    lines = [l.strip() for l in unit.splitlines()]
    assert 'OnFailure=ron-alert@%n.service' in lines
    assert 'SuccessExitStatus=2' in lines
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'ka', Path(fs.project_root) / 'scripts' / 'fpl_session_keepalive.py')
    ka = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ka)
    assert ka.ALERTED == 2


def test_unlocked_browser_login_reports_unsaved(client, state_dir, monkeypatch):
    monkeypatch.setattr(fs, 'STATE_LOCK_TIMEOUT', 0)
    holder = _hold_lock(state_dir)
    try:
        with patch.object(client, '_login_via_browser', return_value=True):
            assert client.login()
        assert client.login_method == 'browser-unsaved'
    finally:
        holder.close()


def test_dir_fsync_io_error_fails_the_save(client, state_dir):
    import errno as _errno
    real_fsync = os.fsync
    calls = {'n': 0}

    def fsync(fd):
        calls['n'] += 1
        if calls['n'] % 2 == 0:          # every directory fsync
            raise OSError(_errno.EIO, 'io')
        return real_fsync(fd)
    with patch.object(fs.os, 'fsync', side_effect=fsync):
        assert not client._write_state_safely({'access_token': 'A'})
    assert client.state_save_failed
