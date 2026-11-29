"""The post-GW workflow must refresh FPL data before detecting the
completed gameweek (ron_clanker-vqn6: GW7 finished after the 02:30
collection and stayed unseen for a day)."""
import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    'post_gameweek_workflow', ROOT / 'scripts' / 'post_gameweek_workflow.py')
wf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wf)


def _run(argv, detect_result, refresh_ok=True, processed=True):
    calls = []

    def fake_run_script(name, args=None, description=None):
        calls.append(('script', name))
        return refresh_ok, ''

    def fake_detect(db, force=False):
        calls.append(('detect',))
        return detect_result

    with patch.object(wf, 'run_script', side_effect=fake_run_script), \
         patch.object(wf, 'get_completed_gameweek', side_effect=fake_detect), \
         patch.object(wf, 'check_already_processed', return_value=processed), \
         patch.object(wf, 'Database', return_value=MagicMock()), \
         patch.object(wf, 'load_config', return_value={}), \
         patch.object(sys, 'argv', ['post_gameweek_workflow.py'] + argv):
        rc = wf.main()
    return rc, calls


def test_refresh_runs_before_detection():
    rc, calls = _run([], detect_result=12)
    assert rc == 0
    assert calls[:2] == [('script', 'collect_fpl_data.py'), ('detect',)]


def test_refresh_runs_even_when_nothing_to_process():
    rc, calls = _run([], detect_result=None)
    assert rc == 0
    assert calls == [('script', 'collect_fpl_data.py'), ('detect',)]


def test_explicit_gw_skips_detection_but_still_refreshes():
    rc, calls = _run(['--gw', '12'], detect_result=None)
    assert rc == 0
    assert ('detect',) not in calls
    assert calls[0] == ('script', 'collect_fpl_data.py')


def test_failed_refresh_with_nothing_detected_exits_nonzero():
    rc, _ = _run([], detect_result=None, refresh_ok=False)
    assert rc == 1


def test_failed_refresh_with_already_processed_exits_nonzero():
    rc, _ = _run([], detect_result=12, refresh_ok=False, processed=True)
    assert rc == 1
