"""ntfy alerts and updates (notifications/ntfy.py, notifications/updates.py)."""

import pytest

from notifications import ntfy, updates
from notifications.slack import SlackNotifier

URL = 'https://ntfy.sh/ron-test-topic-not-real'


class _Resp:
    def __init__(self, code):
        self.status_code = code


@pytest.fixture
def posts(monkeypatch):
    sent = []

    def fake_post(url, data=None, timeout=None, headers=None, **kw):
        sent.append({'url': url, 'data': data, 'headers': headers})
        return _Resp(200)
    monkeypatch.setattr(ntfy.requests, 'post', fake_post)
    return sent


class TestSend:
    def test_no_url_is_a_quiet_no_op(self, posts):
        assert ntfy.send('hello') is False
        assert posts == []

    def test_conftest_blanks_the_real_topic(self, posts):
        # the guard: even the live checkout's .env cannot be picked up
        assert ntfy._alert_url() is None

    def test_posts_body_and_headers(self, posts, monkeypatch):
        monkeypatch.setenv('RON_ALERT_URL', URL)
        assert ntfy.send('GW12 done', title='Ron: GW12', priority='high',
                         tags='warning') is True
        (p,) = posts
        assert p['url'] == URL and p['data'] == b'GW12 done'
        assert p['headers'] == {'Title': 'Ron: GW12', 'Priority': 'high',
                                'Tags': 'warning'}

    def test_unknown_priority_becomes_default(self, posts):
        ntfy.send('x', priority='screaming', url=URL)
        assert posts[0]['headers']['Priority'] == 'default'

    def test_title_is_made_header_safe_and_body_capped(self, posts):
        ntfy.send('é' * 5000, title='Ron — GW12 ✅', url=URL)
        p = posts[0]
        p['headers']['Title'].encode('latin-1')        # would raise
        assert len(p['data']) <= ntfy.MAX_BODY

    def test_http_error_returns_false(self, monkeypatch):
        monkeypatch.setattr(ntfy.requests, 'post', lambda *a, **k: _Resp(500))
        assert ntfy.send('x', url=URL) is False

    def test_exception_never_raises_or_logs_the_topic(self, monkeypatch):
        def boom(url, **kw):
            raise ConnectionError(f"cannot reach {url}")
        monkeypatch.setattr(ntfy.requests, 'post', boom)
        # record directly: other tests reconfigure 'ron_clanker' logging
        logged = []
        monkeypatch.setattr(ntfy.logger, 'warning', logged.append)
        assert ntfy.send('x', url=URL) is False
        assert logged and 'ConnectionError' in logged[0]
        assert 'ron-test-topic' not in ' '.join(logged)

    def test_cli_exit_code(self, posts, monkeypatch):
        assert ntfy.main(['hi']) == 1                  # no topic
        monkeypatch.setenv('RON_ALERT_URL', URL)
        assert ntfy.main(['hi', '--priority', 'high']) == 0
        assert posts[-1]['headers']['Priority'] == 'high'


class TestOpsRoute:
    @pytest.fixture
    def notifier(self, monkeypatch, posts):
        monkeypatch.setenv('RON_ALERT_URL', URL)
        monkeypatch.delenv('SLACK_OPS_WEBHOOK_URL', raising=False)
        return SlackNotifier(webhook_url='https://hooks.invalid/main')

    @pytest.mark.parametrize('text', [
        'ALERT: FPL login failed for GW12. Check credentials!',
        'FATAL: Autonomous pipeline crashed: boom',
        'WARNING: GW12 submission verification mismatch.',
        'Daily Scout failed: timeout',
        '3 GW12 login failures', 'pipeline crashed', 'request timed out',
        'authentication exception', 'Could not fetch current team'])
    def test_failures_push_high(self, notifier, posts, text):
        notifier.send_ops(text)
        assert posts[-1]['headers']['Priority'] == 'high'
        assert posts[-1]['headers']['Title'] == 'Ron ALERT'

    def test_routine_reports_push_low(self, notifier, posts):
        notifier.send_ops('3 rises predicted tonight', context='prices')
        h = posts[-1]['headers']
        assert h['Priority'] == 'low' and h['Title'] == 'Ron: prices'
        assert posts[-1]['data'] == b'[prices] 3 rises predicted tonight'

    def test_muted_league_channel_does_not_mute_ops(self, notifier, posts,
                                                    monkeypatch):
        monkeypatch.setenv('RON_CHANNEL_MUTED', 'true')
        notifier.send_ops('ALERT: x')
        assert len(posts) == 1

    def test_main_channel_never_goes_to_ntfy(self, notifier, posts,
                                             monkeypatch):
        monkeypatch.setenv('RON_CHANNEL_MUTED', 'true')
        notifier.send_ron('Right lads...')
        assert posts == []


NAMES = {1: ('Raya', 'ARS'), 2: ('Gabriel', 'ARS'), 3: ('Tavernier', 'BOU'),
         4: ('Gibbs-White', 'NFO'), 5: ('Cherki', 'MCI'), 6: ('Rogers', 'CHE')}


def _team(**transfers):
    picks = [{'element': el, 'position': i + 1,
              'is_captain': el == 4, 'is_vice_captain': el == 3}
             for i, el in enumerate([1, 2, 3, 4, 6] + list(range(7, 17)))]
    return {'picks': picks, 'chips': [],
            'transfers': {'cost': 4, 'status': 'cost', 'limit': 1,
                          'made': 1, **transfers}}


class TestFormatSubmission:
    def test_transfers_captaincy_and_lines(self):
        text = updates.format_submission(
            12, _team(), [{'event': 12, 'element_out': 5, 'element_in': 6},
                          {'event': 11, 'element_out': 1, 'element_in': 2}],
            NAMES)
        assert 'Transfers: Cherki -> Rogers' in text
        assert 'Raya -> Gabriel' not in text            # last GW's move
        assert 'Captain Gibbs-White, vice Tavernier' in text
        assert 'Chip: none' in text and 'Points hit' not in text
        assert text.splitlines()[-2].startswith('XI: Raya, Gabriel')
        assert text.splitlines()[-1].startswith('Bench: ')

    def test_hit_is_reported(self):
        text = updates.format_submission(12, _team(made=3, limit=1), [], NAMES)
        assert 'Points hit: -8' in text and 'Transfers: none' in text

    def test_wildcard_has_no_hit_and_shows_the_chip(self):
        team = _team(made=9, limit=1, status='unlimited')
        team['chips'] = [{'name': 'wildcard', 'status_for_entry': 'active'},
                         {'name': 'bboost', 'status_for_entry': 'available'}]
        text = updates.format_submission(12, team, [], NAMES)
        assert 'Points hit' not in text and 'Chip: wildcard' in text

    def test_unknown_player_does_not_break_it(self):
        text = updates.format_submission(
            12, _team(), [{'event': 12, 'element_out': 99, 'element_in': 6}],
            NAMES)
        assert '#99 -> Rogers' in text


class TestFormatResult:
    HIST = {'current': [
        {'event': 10, 'points': 67, 'total_points': 602,
         'overall_rank': 2715135, 'event_transfers_cost': 0,
         'points_on_bench': 18},
        {'event': 11, 'points': 39, 'total_points': 641,
         'overall_rank': 2572706, 'event_transfers_cost': 4,
         'points_on_bench': 13}]}
    BOOT = {'events': [{'id': 11, 'average_entry_score': 35}]}
    LEAGUE = {'standings': {'has_next': False, 'results': [
        {'entry': 5, 'rank': 1, 'last_rank': 1},
        {'entry': 7, 'rank': 8, 'last_rank': 8}]}}

    def test_points_rank_move_and_league(self):
        text = updates.format_result(11, self.HIST, self.BOOT, self.LEAGUE, 7)
        assert text.splitlines()[0] == \
            '39 pts (average 35), hit -4, 13 on the bench'
        assert 'Overall rank 2,572,706 (up 142,429); total 641' in text
        assert 'Mini-league: 8 of 2 (was 8)' in text

    def test_league_size_omitted_when_paged(self):
        league = {'standings': {'has_next': True,
                                'results': self.LEAGUE['standings']['results']}}
        text = updates.format_result(11, self.HIST, self.BOOT, league, 7)
        assert 'Mini-league: 8 (was 8)' in text

    def test_missing_gameweek_gives_none(self):
        assert updates.format_result(12, self.HIST, self.BOOT, None, 7) is None

    def test_without_league_or_previous_gw(self):
        hist = {'current': [self.HIST['current'][0]]}
        text = updates.format_result(10, hist, {'events': []}, None, 7)
        assert text.splitlines()[0] == '67 pts, 18 on the bench'
        assert 'Overall rank 2,715,135; total 602' in text
        assert 'Mini-league' not in text


class TestSendWrappers:
    def test_submission_update_never_raises(self, monkeypatch):
        class Client:
            def get_my_team(self):
                raise RuntimeError('session expired')
        assert updates.send_submission_update(12, Client()) is False

    def test_result_update_never_raises(self, monkeypatch):
        monkeypatch.setenv('FPL_TEAM_ID', '7')
        def boom(path):
            raise ConnectionError('down')
        monkeypatch.setattr(updates, '_get', boom)
        assert updates.send_result_update(11) is False

    def test_result_update_sends_formatted_text(self, monkeypatch):
        monkeypatch.setenv('FPL_TEAM_ID', '7')
        monkeypatch.setenv('FPL_LEAGUE_ID', '3')
        data = {'entry/7/history/': TestFormatResult.HIST,
                'bootstrap-static/': TestFormatResult.BOOT,
                'leagues-classic/3/standings/': TestFormatResult.LEAGUE}
        monkeypatch.setattr(updates, '_get', lambda p: data[p])
        got = []
        monkeypatch.setattr(updates.ntfy, 'send',
                            lambda text, title, **k: got.append((title, text)) or True)
        assert updates.send_result_update(11) is True
        assert got[0][0] == 'Ron: GW11 result'
        assert got[0][1].startswith('39 pts')


class TestHardTimeout:
    def test_hung_post_is_abandoned(self, monkeypatch):
        import threading, time
        release = threading.Event()

        def hang(*a, **k):
            release.wait(5)
            return _Resp(200)
        monkeypatch.setattr(ntfy.requests, 'post', hang)
        monkeypatch.setattr(ntfy, 'HARD_TIMEOUT', 0.2)
        t0 = time.monotonic()
        assert ntfy.send('x', url=URL) is False
        assert time.monotonic() - t0 < 2
        release.set()

    def test_hung_update_is_abandoned(self, monkeypatch):
        import threading, time
        release = threading.Event()

        class Client:
            def get_my_team(self):
                release.wait(5)
                return None
        monkeypatch.setattr(updates, 'UPDATE_TIMEOUT', 0.2)
        t0 = time.monotonic()
        assert updates.send_submission_update(12, Client()) is False
        assert time.monotonic() - t0 < 2
        release.set()

    def test_bounded_returns_value_and_swallows_errors(self):
        assert ntfy.bounded(lambda: 7, 1) == 7
        assert ntfy.bounded(lambda: 1 / 0, 1) is None

    def test_hung_slack_webhook_is_abandoned(self, monkeypatch):
        import threading, time
        from notifications import slack
        release = threading.Event()

        def hang(*a, **k):
            release.wait(5)
            return _Resp(200)
        monkeypatch.setattr(slack.requests, 'post', hang)
        monkeypatch.setattr(slack, 'SLACK_HARD_TIMEOUT', 0.2)
        t0 = time.monotonic()
        assert SlackNotifier(webhook_url='https://hooks.invalid/x')._post(
            'https://hooks.invalid/x', 'hi') is False
        assert time.monotonic() - t0 < 2
        release.set()
