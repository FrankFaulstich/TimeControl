import unittest
import unittest.mock
import ast
import hashlib
import json
import shutil
import os
import sys
import tempfile
import threading
import time
import types
import zipfile

# Add parent directory to path to import modules from root
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import requests
import update


class _Clock:
    """
    The clocks update.py reads: the one the answer in memory goes by, and the
    one the note in LAST_CHECK_FILE does.

    They stand still until a test puts them forward, and at whole numbers. Ten
    minutes added to the real one are not always ten minutes when it is taken
    away again - (812.343 + 600) - 812.343 is a little less - and on Windows
    it may not have moved on in between, up to Python 3.12.
    """

    sleep = staticmethod(time.sleep)

    def __init__(self):
        self.ahead = 0
        self.at_boot = 0

    def monotonic(self):
        return 1000 + self.ahead - self.at_boot

    def time(self):
        return 1800000000 + self.ahead

    def boot(self):
        """The computer is started again, and monotonic() begins anew."""
        self.at_boot = self.ahead


def _an_installation_of_its_own(test):
    """
    For a test that asks for updates: an empty scratch directory to work in,
    where LAST_CHECK_FILE is kept, nothing known about releases yet, and a
    clock to put forward, which is returned.
    """
    home = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, home, True)
    test.addCleanup(os.chdir, os.getcwd())
    os.chdir(home)
    clock = _Clock()
    for name, value in (('_release_check', update._ReleaseCheck()), ('time', clock)):
        patcher = unittest.mock.patch.object(update, name, value)
        patcher.start()
        test.addCleanup(patcher.stop)
    return clock


class TestUpdate(unittest.TestCase):
    """
    Unit tests for update.py's check_for_updates() and download_update().

    These cover both the pre-existing "no internet" behavior (a raised
    requests exception is caught and turned into a safe default return
    value) and today's fix: a network call that never returns at all
    (simulating a DNS black hole) must still make check_for_updates()/
    download_update() return within their configured deadline instead of
    hanging the whole process.
    """

    def setUp(self):
        """Runs before each test to make sure no leftover update.zip exists."""
        if os.path.exists(update.UPDATE_ZIP_FILE):
            os.remove(update.UPDATE_ZIP_FILE)

    def tearDown(self):
        """Runs after each test to clean up any update.zip created by a test."""
        if os.path.exists(update.UPDATE_ZIP_FILE):
            os.remove(update.UPDATE_ZIP_FILE)

    # --- check_for_updates() ---

    @unittest.mock.patch('update._get_github_repo_from_config')
    @unittest.mock.patch('update.requests.get')
    def test_check_for_updates_happy_path_new_version_available(self, mock_get, mock_get_repo):
        """A newer tag_name on GitHub should be reported as an available update."""
        mock_get_repo.return_value = "someuser/somerepo"
        mock_response = unittest.mock.MagicMock()
        mock_response.raise_for_status = unittest.mock.MagicMock()
        mock_response.json.return_value = {"tag_name": "v99.0", "zipball_url": "http://x/z"}
        mock_get.return_value = mock_response

        result = update.check_for_updates("1.0")

        self.assertEqual(result, (True, "99.0", "http://x/z"))

    @unittest.mock.patch('update._get_github_repo_from_config')
    @unittest.mock.patch('update.requests.get')
    def test_check_for_updates_no_update_available(self, mock_get, mock_get_repo):
        """A tag_name older than the current version should report no update."""
        mock_get_repo.return_value = "someuser/somerepo"
        mock_response = unittest.mock.MagicMock()
        mock_response.raise_for_status = unittest.mock.MagicMock()
        mock_response.json.return_value = {"tag_name": "v0.5", "zipball_url": "http://x/z"}
        mock_get.return_value = mock_response

        result = update.check_for_updates("1.0")

        self.assertEqual(result, (False, None, None))

    @unittest.mock.patch('update._get_github_repo_from_config')
    @unittest.mock.patch('update.requests.get')
    def test_check_for_updates_request_exception_returns_safely(self, mock_get, mock_get_repo):
        """
        Existing behavior (predates today's fix): a network error raised by
        requests.get must be caught and turned into the safe "no update"
        default, never propagated to the caller.
        """
        mock_get_repo.return_value = "someuser/somerepo"
        mock_get.side_effect = requests.exceptions.ConnectionError("no route to host")

        result = update.check_for_updates("1.0")

        self.assertEqual(result, (False, None, None))

    @unittest.mock.patch('update.UPDATE_CHECK_DEADLINE', 1)
    @unittest.mock.patch('update._get_github_repo_from_config')
    @unittest.mock.patch('update.requests.get')
    def test_check_for_updates_hung_network_call_returns_within_deadline(self, mock_get, mock_get_repo):
        """
        Regression test for today's fix: even if requests.get NEVER returns
        (simulating a true DNS black-hole, not just a slow response),
        check_for_updates() must still come back within UPDATE_CHECK_DEADLINE
        instead of hanging forever.
        """
        mock_get_repo.return_value = "someuser/somerepo"
        mock_get.side_effect = lambda *args, **kwargs: threading.Event().wait()

        start = time.monotonic()
        result = update.check_for_updates("1.0")
        elapsed = time.monotonic() - start

        self.assertEqual(result, (False, None, None))
        self.assertLess(elapsed, 5, "check_for_updates() did not return within its deadline")

    # --- download_update() ---

    @unittest.mock.patch('update.DOWNLOAD_DEADLINE', 1)
    @unittest.mock.patch('update.requests.get')
    def test_download_update_hung_network_call_returns_within_deadline(self, mock_get):
        """
        Regression test for today's fix: even if requests.get NEVER returns,
        download_update() must still come back within DOWNLOAD_DEADLINE
        instead of hanging forever.
        """
        mock_get.side_effect = lambda *args, **kwargs: threading.Event().wait()

        start = time.monotonic()
        result = update.download_update("http://x/z")
        elapsed = time.monotonic() - start

        self.assertFalse(result)
        self.assertLess(elapsed, 5, "download_update() did not return within its deadline")

    @unittest.mock.patch('update.requests.get')
    def test_download_update_request_exception_returns_safely(self, mock_get):
        """
        Existing behavior (predates today's fix): a network error raised by
        requests.get must be caught and turned into a safe False return,
        never propagated to the caller.
        """
        mock_get.side_effect = requests.exceptions.ConnectionError("no route to host")

        result = update.download_update("http://x/z")

        self.assertFalse(result)

    # --- should_check_for_updates() ---
    #
    # It used to say yes on every change of view, and the interface waited
    # for GitHub each time (issue #641). Now it asks whether the last answer
    # has run out, and a change of view has nothing to do with it.

    def test_should_check_for_updates_when_github_has_never_been_asked(self):
        self.assertTrue(update.should_check_for_updates(None, 1000.0))

    def test_should_check_for_updates_not_while_the_answer_is_fresh(self):
        self.assertFalse(update.should_check_for_updates(1000.0, 1000.0))
        self.assertFalse(update.should_check_for_updates(
            1000.0, 1000.0 + update.UPDATE_CHECK_INTERVAL - 1))

    def test_should_check_for_updates_once_the_interval_is_up(self):
        self.assertTrue(update.should_check_for_updates(
            1000.0, 1000.0 + update.UPDATE_CHECK_INTERVAL))
        self.assertTrue(update.should_check_for_updates(
            1000.0, 1000.0 + 3 * update.UPDATE_CHECK_INTERVAL))

    def test_should_check_for_updates_takes_the_interval_it_is_given(self):
        self.assertFalse(update.should_check_for_updates(1000.0, 1009.0, interval=10))
        self.assertTrue(update.should_check_for_updates(1000.0, 1010.0, interval=10))

    def test_an_hour_is_how_long_an_answer_is_good_for(self):
        self.assertEqual(update.UPDATE_CHECK_INTERVAL, 60 * 60)


class TestTheInterfaceNeverWaitsForGitHub(unittest.TestCase):
    """
    known_update(), which the interface calls on every run (issue #641).

    It used to ask GitHub on every change of view and wait for the answer -
    76-96 ms a time, and up to UPDATE_CHECK_DEADLINE on a bad network - with
    an unauthenticated request GitHub allows sixty times an hour. Now the
    answer is kept for an hour and fetched by a thread.

    Each test starts with nothing known, and check_for_updates() replaced:
    nothing here reaches the network.
    """

    VERSION = "1.0"

    def setUp(self):
        self.clock = _an_installation_of_its_own(self)
        asking = unittest.mock.patch.object(
            update, 'check_for_updates',
            unittest.mock.MagicMock(return_value=(True, "99.0", "http://x/z")))
        self.asked = asking.start()
        self.addCleanup(asking.stop)
        # Run before all of the above is undone: a thread still under way would
        # otherwise ask the real GitHub, or leave its answer for the next test.
        self.addCleanup(self._wait_for_the_threads)

    @staticmethod
    def _wait_for_the_threads():
        for thread in threading.enumerate():
            if thread.name == 'update-check':
                thread.join(5)

    def _answer(self, version=None):
        """What known_update() says once the thread it started is done."""
        version = version or self.VERSION
        update.known_update(version)
        self._wait_for_the_threads()
        return update.known_update(version)

    def _an_hour_later(self):
        self.clock.ahead += update.UPDATE_CHECK_INTERVAL

    def _ten_minutes_later(self):
        self.clock.ahead += update.UPDATE_RETRY_INTERVAL

    def _held_up(self):
        """
        Makes check_for_updates() wait until released, as GitHub does on a bad
        network, and returns (asked, release) - asked is set once it is called.
        """
        asked, release = threading.Event(), threading.Event()
        answer = self.asked.return_value

        def slow(version, **unused):
            asked.set()
            release.wait(5)
            return answer
        self.asked.side_effect = slow
        self.addCleanup(release.set)
        return asked, release

    def test_it_does_not_wait_for_the_answer(self):
        asked, release = self._held_up()
        started = time.monotonic()
        self.assertIsNone(update.known_update(self.VERSION))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(asked.wait(5), "nobody asked GitHub")
        release.set()

    def test_a_later_call_has_the_answer(self):
        self.assertEqual(self._answer(),
                         {'available': True, 'version': "99.0", 'url': "http://x/z"})
        self.asked.assert_called_once_with(self.VERSION, unanswered=None)

    def test_and_says_so_when_there_is_nothing_new(self):
        self.asked.return_value = (False, None, None)
        self.assertEqual(self._answer(), {'available': False})

    def test_changing_views_asks_nobody(self):
        """Every run of the interface calls it - a click, a tab, the 5 s tick."""
        self._answer()
        for _ in range(50):
            update.known_update(self.VERSION)
        self._wait_for_the_threads()
        self.assertEqual(self.asked.call_count, 1)

    def test_nor_does_anything_before_the_hour_is_up(self):
        self._answer()
        self.clock.ahead += update.UPDATE_CHECK_INTERVAL - 60
        self._answer()
        self.assertEqual(self.asked.call_count, 1)

    def test_after_it_github_is_asked_again(self):
        """And so a new release shows within the hour of its coming out."""
        self.asked.return_value = (False, None, None)
        self.assertEqual(self._answer(), {'available': False})
        self.asked.return_value = (True, "99.1", "http://x/y")
        self._an_hour_later()
        self.assertEqual(self._answer(),
                         {'available': True, 'version': "99.1", 'url': "http://x/y"})
        self.assertEqual(self.asked.call_count, 2)

    def test_meanwhile_the_last_answer_still_stands(self):
        self._answer()
        asked, release = self._held_up()
        self._an_hour_later()
        self.assertEqual(update.known_update(self.VERSION)['version'], "99.0")
        self.assertTrue(asked.wait(5))
        release.set()

    def test_one_request_at_a_time(self):
        asked, release = self._held_up()
        update.known_update(self.VERSION)
        self.assertTrue(asked.wait(5))
        for _ in range(5):
            self._an_hour_later()
            self.assertIsNone(update.known_update(self.VERSION))
        release.set()
        self._wait_for_the_threads()
        self.assertEqual(self.asked.call_count, 1)

    def test_an_answer_for_another_version_is_not_handed_out(self):
        self._answer()
        self.asked.return_value = (False, None, None)
        self.assertIsNone(update.known_update("2.0"))
        self.assertEqual(self._answer("2.0"), {'available': False})
        self.assertEqual(self.asked.call_args_list,
                         [unittest.mock.call(self.VERSION, unanswered=None),
                          unittest.mock.call("2.0", unanswered=None)])

    def test_nor_one_that_arrives_after_the_version_changed(self):
        asked, release = self._held_up()
        update.known_update(self.VERSION)
        self.assertTrue(asked.wait(5))
        self.assertIsNone(update.known_update("2.0"))
        release.set()
        self._wait_for_the_threads()
        self.asked.side_effect = None
        self.asked.return_value = (False, None, None)
        self.assertIsNone(update.known_update("2.0"))
        self._wait_for_the_threads()
        self.assertEqual(update.known_update("2.0"), {'available': False})

    def test_one_request_however_many_ask_at_once(self):
        """Each browser tab runs the interface in a thread of its own."""
        rounds, callers = 10, 16
        for _ in range(rounds):
            together = threading.Barrier(callers)

            def run():
                together.wait(5)
                update.known_update(self.VERSION)
            threads = [threading.Thread(target=run) for _ in range(callers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
            self._wait_for_the_threads()
            self._an_hour_later()
        self.assertEqual(self.asked.call_count, rounds)

    def test_the_thread_does_not_keep_the_process_alive(self):
        """Quitting must not wait for GitHub."""
        asked, release = self._held_up()
        update.known_update(self.VERSION)
        self.assertTrue(asked.wait(5))
        threads = [t for t in threading.enumerate() if t.name == 'update-check']
        self.assertTrue(threads)
        self.assertTrue(all(thread.daemon for thread in threads))
        release.set()

    # --- when GitHub gives no answer ---
    #
    # check_for_updates() hands back None then, which is what known_update()
    # asks it for - its usual (False, None, None) would read as "nothing new",
    # and would be kept as that for the hour.

    def test_no_answer_is_not_news_that_there_is_nothing_new(self):
        self.asked.return_value = None
        self.assertIsNone(self._answer())

    def test_nor_does_it_take_away_the_answer_before_it(self):
        """Or a notice already showing would go from every tab for the hour."""
        self._answer()
        self.asked.return_value = None
        self._an_hour_later()
        self.assertEqual(self._answer()['version'], "99.0")

    def test_github_is_asked_again_ten_minutes_later(self):
        self.asked.return_value = None
        self._answer()
        self.asked.return_value = (True, "99.0", "http://x/z")
        self.clock.ahead += update.UPDATE_RETRY_INTERVAL - 1
        self.assertIsNone(self._answer())
        self.clock.ahead += 1
        self.assertTrue(self._answer()['available'])
        self.assertEqual(self.asked.call_count, 2)

    def test_and_once_it_answers_the_hour_applies_again(self):
        self.asked.return_value = None
        self._answer()
        self.asked.return_value = (True, "99.0", "http://x/z")
        self._ten_minutes_later()
        self._answer()
        self._ten_minutes_later()
        self._answer()
        self.assertEqual(self.asked.call_count, 2)

    def test_ten_minutes_is_how_soon(self):
        """What issue #661 asks for."""
        self.assertEqual(update.UPDATE_RETRY_INTERVAL, 10 * 60)

    def test_a_check_that_fails_leaves_the_way_open_for_the_next(self):
        """Something check_for_updates() does not catch is no answer either."""
        self.asked.side_effect = RuntimeError("not what check_for_updates() raises")
        with unittest.mock.patch('builtins.print'):
            self.assertIsNone(self._answer())
        self.asked.side_effect = None
        self._ten_minutes_later()
        self.assertTrue(self._answer()['available'])

    def test_and_the_answer_before_it_stands(self):
        self._answer()
        self.asked.side_effect = RuntimeError("not what check_for_updates() raises")
        self._an_hour_later()
        with unittest.mock.patch('builtins.print'):
            self.assertEqual(self._answer()['version'], "99.0")

    def test_no_thread_to_be_had_is_no_error(self):
        thread = unittest.mock.MagicMock()
        thread.return_value.start.side_effect = RuntimeError("can't start new thread")
        # update's own name for the module, not the module: other threads of
        # this process must still get theirs.
        with unittest.mock.patch.object(update, 'threading', types.SimpleNamespace(Thread=thread)):
            self.assertIsNone(update.known_update(self.VERSION))
        self.assertFalse(update._release_check.asking)
        self._ten_minutes_later()
        self.assertTrue(self._answer()['available'])

    def test_what_it_hands_out_is_a_copy(self):
        """Each session keeps what it is given in its own session state."""
        self._answer()['available'] = False
        self.assertTrue(update.known_update(self.VERSION)['available'])

    def test_the_thread_cannot_reach_the_session_state(self):
        """Streamlit's session state belongs to the script run, not to a thread."""
        with open(update.__file__, encoding='utf-8') as handle:
            tree = ast.parse(handle.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split('.')[0])
        self.assertNotIn('streamlit', imported)


class TestWhenGitHubCannotBeReached(unittest.TestCase):
    """
    known_update() through the real check_for_updates(), with only the network
    replaced.

    check_for_updates() catches what the network throws at it, so a failure
    reaches the thread as what it returns. It has to reach it as no answer, not
    as "nothing new": that was kept for the hour, and a moment without Wi-Fi
    took a notice already showing away from every tab until it was up.
    """

    VERSION = "1.0"

    def setUp(self):
        self.clock = _an_installation_of_its_own(self)
        for patcher in (
                unittest.mock.patch.object(update, '_get_github_repo_from_config',
                                           return_value="someuser/somerepo"),
                unittest.mock.patch('builtins.print')):
            patcher.start()
            self.addCleanup(patcher.stop)
        getting = unittest.mock.patch('update.requests.get')
        self.get = getting.start()
        self.addCleanup(getting.stop)
        self.get.return_value = self._release("v99.0")
        self.addCleanup(TestTheInterfaceNeverWaitsForGitHub._wait_for_the_threads)

    @staticmethod
    def _release(tag, zipball_url="http://x/z"):
        response = unittest.mock.MagicMock()
        response.json.return_value = {"tag_name": tag, "zipball_url": zipball_url}
        return response

    def _answer(self):
        update.known_update(self.VERSION)
        TestTheInterfaceNeverWaitsForGitHub._wait_for_the_threads()
        return update.known_update(self.VERSION)

    def _later(self, seconds):
        self.clock.ahead += seconds

    def test_a_dropped_connection_takes_nothing_away(self):
        self.assertEqual(self._answer()['version'], "99.0")
        self.get.side_effect = requests.exceptions.ConnectionError("no route to host")
        self._later(update.UPDATE_CHECK_INTERVAL)
        self.assertEqual(self._answer()['version'], "99.0")
        self.get.side_effect = None
        self._later(update.UPDATE_RETRY_INTERVAL)
        self.assertEqual(self._answer()['version'], "99.0")
        self.assertEqual(self.get.call_count, 3)

    def test_nor_does_a_refusal_from_github(self):
        """403 is what GitHub says once the sixty requests of an hour are spent."""
        self._answer()
        refused = self._release("v99.0")
        refused.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "403 rate limit exceeded")
        self.get.return_value = refused
        self._later(update.UPDATE_CHECK_INTERVAL)
        self.assertEqual(self._answer()['version'], "99.0")

    def test_offline_at_the_start_means_asking_again_ten_minutes_later(self):
        self.get.side_effect = requests.exceptions.ConnectionError("no route to host")
        self.assertIsNone(self._answer())
        self.get.side_effect = None
        self._later(update.UPDATE_RETRY_INTERVAL)
        self.assertEqual(self._answer()['version'], "99.0")

    def test_so_does_a_release_without_a_download_yet(self):
        """Its files are uploaded after the release itself is published."""
        self.get.return_value = self._release("v99.0", zipball_url=None)
        self.assertIsNone(self._answer())
        self.get.return_value = self._release("v99.0")
        self._later(update.UPDATE_RETRY_INTERVAL)
        self.assertEqual(self._answer()['version'], "99.0")

    def test_nothing_new_is_an_answer_and_kept_for_the_hour(self):
        self.get.return_value = self._release("v0.5")
        self.assertEqual(self._answer(), {'available': False})
        self._later(update.UPDATE_RETRY_INTERVAL)
        self._answer()
        self.assertEqual(self.get.call_count, 1)

    def test_so_is_a_check_switched_off(self):
        """An empty github_repo in config.json - asking again would change nothing."""
        update._get_github_repo_from_config.return_value = None
        self.assertEqual(self._answer(), {'available': False})
        self._later(update.UPDATE_RETRY_INTERVAL)
        self._answer()
        self.get.assert_not_called()
        self.assertEqual(update._release_check.ask_again_after, update.UPDATE_CHECK_INTERVAL)


class TestGitHubIsNotAskedTwiceWithinTenMinutes(unittest.TestCase):
    """
    Issue #661: GitHub answered "403 rate limit exceeded", and the application
    is to ask only if ten minutes have passed.

    The interface kept to that while it ran, but a start knew nothing of the
    request before it, and neither did the launcher, which asks on the way
    out. So a request is noted beside the application, and both go by the
    note. Only the network is replaced here.
    """

    VERSION = "1.0"
    NEWER = (True, "99.0", "http://x/z")

    def setUp(self):
        self.clock = _an_installation_of_its_own(self)
        silent = unittest.mock.patch('builtins.print')
        silent.start()
        self.addCleanup(silent.stop)
        getting = unittest.mock.patch('update.requests.get')
        self.get = getting.start()
        self.addCleanup(getting.stop)
        self.get.return_value = TestWhenGitHubCannotBeReached._release("v99.0")
        self.addCleanup(TestTheInterfaceNeverWaitsForGitHub._wait_for_the_threads)

    def _started_again(self):
        """
        A new process, and the computer started again before it: what is in
        memory is gone, and only the time of day has gone on.
        """
        TestTheInterfaceNeverWaitsForGitHub._wait_for_the_threads()
        self.clock.boot()
        update._release_check = update._ReleaseCheck()     # undone by the patcher in setUp()

    def _interface(self, version=None):
        """What the interface knows once its thread is done."""
        update.known_update(version or self.VERSION)
        TestTheInterfaceNeverWaitsForGitHub._wait_for_the_threads()
        return update.known_update(version or self.VERSION)

    def _launcher(self, version=None):
        """What the launcher goes by on the way out, a process of its own."""
        return update.check_for_updates_if_due(version or self.VERSION)[0]

    def test_starting_again_does_not_ask_again(self):
        first = self._interface()
        for _ in range(5):
            self._started_again()
            self.assertEqual(self._interface(), first)
        self.assertEqual(first['version'], "99.0")
        self.assertEqual(self.get.call_count, 1)

    def test_nor_does_the_launcher_on_the_way_out(self):
        self._interface()
        self.assertEqual(self._launcher(), self.NEWER)
        self.assertEqual(self.get.call_count, 1)

    def test_nor_the_start_after_that(self):
        self.assertEqual(self._launcher(), self.NEWER)
        self.assertEqual(self._interface()['version'], "99.0")
        self.assertEqual(self.get.call_count, 1)

    def test_nothing_new_is_remembered_as_well(self):
        self.get.return_value = TestWhenGitHubCannotBeReached._release("v0.5")
        self.assertEqual(self._interface(), {'available': False})
        self._started_again()
        self.assertEqual(self._interface(), {'available': False})
        self.assertEqual(self._launcher(), (False, None, None))
        self.assertEqual(self.get.call_count, 1)

    def test_and_so_is_a_refusal(self):
        """The case from the issue: asking again would only be refused again."""
        self.get.return_value = unittest.mock.MagicMock()
        self.get.return_value.raise_for_status.side_effect = requests.exceptions.HTTPError(
            "403 rate limit exceeded")
        self.assertIsNone(self._interface())
        self._started_again()
        self.assertIsNone(self._interface())
        self.assertIsNone(self._launcher())
        self.assertEqual(self.get.call_count, 1)

    def test_ten_minutes_after_the_last_time_it_is_asked_again(self):
        self._interface()
        self.clock.ahead += update.UPDATE_RETRY_INTERVAL - 1
        self._started_again()
        self._interface()
        self.assertEqual(self.get.call_count, 1)
        self.clock.ahead += 1
        self._started_again()
        self.get.return_value = TestWhenGitHubCannotBeReached._release("v99.1")
        self.assertEqual(self._interface()['version'], "99.1")
        self.assertEqual(self.get.call_count, 2)

    def test_an_answer_taken_over_is_as_old_as_it_is(self):
        """Not good for another hour from the start that found it."""
        self._interface()
        self.clock.ahead += 8 * 60
        self._started_again()
        self._interface()
        self.clock.ahead += update.UPDATE_CHECK_INTERVAL - 8 * 60 - 1
        self._interface()
        self.assertEqual(self.get.call_count, 1)
        self.clock.ahead += 1
        self._interface()
        self.assertEqual(self.get.call_count, 2)

    def test_and_no_answer_is_too(self):
        self.get.side_effect = requests.exceptions.ConnectionError("no route to host")
        self._interface()
        self.clock.ahead += 8 * 60
        self._started_again()
        self.assertIsNone(self._interface())
        self.get.side_effect = None
        self.clock.ahead += 2 * 60
        self.assertEqual(self._interface()['version'], "99.0")
        self.assertEqual(self.get.call_count, 2)

    def test_closed_while_github_is_being_asked(self):
        """The thread ends with the process, and the launcher asks next."""
        asked, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(*unused_args, **unused_kwargs):
            asked.set()
            release.wait(5)
            raise requests.exceptions.ConnectionError("no route to host")
        self.get.side_effect = slow
        update.known_update(self.VERSION)
        self.assertTrue(asked.wait(5))
        self.assertIsNone(self._launcher())
        self.assertEqual(self.get.call_count, 1)

    def test_another_version_asks_for_itself(self):
        """After an update or a rollback: what is new depends on what is running."""
        self._interface()
        self._started_again()
        self.assertEqual(self._interface("99.0"), {'available': False})
        self.assertEqual(self.get.call_count, 2)

    def test_so_does_another_repository(self):
        self._interface()
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'update': {'github_repo': 'someone/fork'}}, handle)
        self._launcher()
        self.assertEqual(self.get.call_count, 2)
        self.assertIn('/someone/fork/', self.get.call_args.args[0])

    def test_and_the_windows_build(self):
        """It wants the .exe of the release, a checkout the zip."""
        self._interface()
        with unittest.mock.patch.object(update, 'is_frozen', return_value=True):
            self._launcher()
        self.assertEqual(self.get.call_count, 2)

    def test_a_check_switched_off_notes_nothing(self):
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump({'update': {'github_repo': ''}}, handle)
        self.assertEqual(self._interface(), {'available': False})
        self.assertEqual(self._launcher(), (False, None, None))
        self.get.assert_not_called()
        self.assertEqual(os.listdir('.'), ['config.json'])

    def test_a_clock_put_back_does_not_silence_it(self):
        """Or a clock a year ahead once would mean no check for a year."""
        self.clock.ahead = 365 * 24 * 60 * 60
        self._interface()
        self.clock.ahead = 0
        self._started_again()
        self._interface()
        self.assertEqual(self.get.call_count, 2)

    def test_a_note_that_cannot_be_read_means_asking(self):
        self._interface()
        with open(update.LAST_CHECK_FILE, encoding='utf-8') as handle:
            good = json.load(handle)
        self.assertEqual(self._launcher(), self.NEWER)
        self.assertEqual(self.get.call_count, 1)
        for count, body in enumerate((
                '', 'not json', '[]', '{}', '[' * 100000 + ']' * 100000,
                json.dumps({**good, 'asked_at': None}),
                json.dumps({**good, 'asked_at': str(good['asked_at'])}),
                json.dumps({**good, 'asked_at': float('nan')}),
                json.dumps({**good, 'found': 'yes'}),
                json.dumps({**good, 'found': [True, "99.0"]}),
                json.dumps({**good, 'found': [True, None, None]}),
                json.dumps({**good, 'found': [True, "99.0", 5]})), start=2):
            with self.subTest(body=body[:120]):
                with open(update.LAST_CHECK_FILE, 'w', encoding='utf-8') as handle:
                    handle.write(body)
                self.assertEqual(self._launcher(), self.NEWER)
                self.assertEqual(self.get.call_count, count)

    def test_nor_is_one_that_cannot_be_written_an_error(self):
        os.makedirs(update.LAST_CHECK_FILE + '.tmp')
        self.assertEqual(self._interface()['version'], "99.0")
        self.assertEqual(self._interface()['version'], "99.0")
        self.assertEqual(self.get.call_count, 1)

    def _windows_refuses(self, *times):
        """os.replace() that is refused at these calls, counted from 1, or at every one."""
        really, self.renamed = os.replace, 0

        def replace(source, target):
            self.renamed += 1
            if not times or self.renamed in times:
                raise PermissionError(13, 'Access is denied')
            return really(source, target)
        return unittest.mock.patch('update.os.replace', side_effect=replace)

    def test_the_answer_is_noted_though_windows_refuses_for_a_moment(self):
        """A scanner looks at the note of the request just as the answer is to replace it."""
        with self._windows_refuses(2, 3):
            self._interface()
        self.assertEqual(self.renamed, 4)
        self.assertEqual(self._launcher(), self.NEWER)
        self.assertEqual(self.get.call_count, 1)

    def test_and_given_up_on_if_it_goes_on(self):
        with self._windows_refuses(), unittest.mock.patch.object(self.clock, 'sleep') as slept:
            self.assertEqual(self._interface()['version'], "99.0")
        self.assertLessEqual(slept.call_count * 0.025, 2)       # two writes, a second each
        self.assertEqual(os.listdir('.'), [])

    def test_the_note_stays_out_of_the_backup_before_an_update(self):
        self._interface()
        with zipfile.ZipFile(update.UPDATE_ZIP_FILE, 'w') as archive:
            archive.writestr('Owner-TimeControl-abc/tt/TimeTracker.py', '    VERSION = "99.0"\n')
        update.install_update()
        self.assertTrue(os.path.exists(update.LAST_CHECK_FILE))
        with zipfile.ZipFile('prev-version.zip') as backup:
            self.assertNotIn(update.LAST_CHECK_FILE,
                             [os.path.basename(name) for name in backup.namelist()])

    def test_and_is_never_committed(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(update.__file__)), '.gitignore'),
                  encoding='utf-8') as handle:
            self.assertIn(update.LAST_CHECK_FILE, handle.read().split())


def _fake_github(exe_bytes=b"", checksum=None, checksum_status=200):
    """
    Stands in for requests.get across both calls a frozen update makes: the
    small one for the published checksum and the streamed one for the
    executable itself. Dispatches on the URL, so a test can hand back a
    mismatching checksum or a 404 without caring about call order.
    """
    def fake_get(url, *unused_args, **unused_kwargs):
        response = unittest.mock.MagicMock()
        if url.endswith(update.CHECKSUM_SUFFIX):
            response.status_code = checksum_status
            response.text = "%s  TimeControl.exe\n" % checksum if checksum else ""
            return response
        response.status_code = 200
        response.raise_for_status = unittest.mock.MagicMock()
        response.iter_content = lambda chunk_size=1: [exe_bytes]
        return response
    return fake_get


class TestWhichRepositoryIsAsked(unittest.TestCase):
    """
    Where the update check gets the repository from.

    This is what stopped the Windows build ever noticing a new version. The
    repository was read from config.json and nowhere else, and a Windows
    installation is one .exe in an otherwise empty directory: the config.json
    the application writes for itself on first start holds a language and
    nothing more. Every check found no repository, said so on a console that
    a windowed application does not have, and reported "no update available"
    for the life of the installation.

    The tests run in a directory of their own, because the file being read is
    "config.json" relative to the working directory - the same reason the
    defect only ever showed itself where nobody had put one there.
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.here = os.getcwd()
        self.addCleanup(os.chdir, self.here)
        os.chdir(self.tmp)

    def _config(self, **contents):
        import json
        with open('config.json', 'w', encoding='utf-8') as handle:
            json.dump(contents, handle)

    def test_a_fresh_installation_knows_where_to_look(self):
        """
        The regression itself: nothing but the application, and the check
        still has a repository to ask.
        """
        self.assertEqual(update._get_github_repo_from_config(),
                         update.DEFAULT_GITHUB_REPO)

    def test_and_so_does_one_whose_config_says_nothing_about_updates(self):
        """What the first start actually writes: a language, and no more."""
        self._config(language="en")
        self.assertEqual(update._get_github_repo_from_config(),
                         update.DEFAULT_GITHUB_REPO)

    def test_the_default_is_this_project(self):
        """
        A build is made from a repository; there is nothing here for a user
        to decide, which is why there can be a default at all.
        """
        self.assertEqual(update.DEFAULT_GITHUB_REPO,
                         "FrankFaulstich/TimeControl")

    def test_a_configured_repository_still_wins(self):
        """Somebody running a fork has to be able to say so."""
        self._config(update={"github_repo": "somebody/fork"})
        self.assertEqual(update._get_github_repo_from_config(), "somebody/fork")

    def test_an_empty_one_switches_the_check_off(self):
        """
        The way out for anyone who does not want the application talking to
        GitHub at all. Deliberately not the same as saying nothing.
        """
        self._config(update={"github_repo": ""})
        self.assertIsNone(update._get_github_repo_from_config())
        self.assertEqual(update.check_for_updates("1.0"), (False, None, None))

    def test_whitespace_is_not_a_repository_either(self):
        self._config(update={"github_repo": "   "})
        self.assertIsNone(update._get_github_repo_from_config())

    def test_a_value_that_is_not_a_name_is_not_replaced_by_a_guess(self):
        self._config(update={"github_repo": 7})
        self.assertIsNone(update._get_github_repo_from_config())

    def test_an_unreadable_config_falls_back_rather_than_giving_up(self):
        """
        The repository is neither a secret nor a preference. Refusing to look
        for updates because of a stray comma helps nobody.
        """
        with open('config.json', 'w', encoding='utf-8') as handle:
            handle.write('{ this is not json')
        self.assertEqual(update._get_github_repo_from_config(),
                         update.DEFAULT_GITHUB_REPO)

    def test_and_so_does_one_that_is_not_utf_8(self):
        """
        Saved by hand in Windows' own encoding, an umlaut in it (issue #669).
        Read as UTF-8 - as on every Python since 3.15, and here on every one -
        that is an error of its own, and not a JSONDecodeError.
        """
        with open('config.json', 'wb') as handle:
            handle.write('{"user": "Jörg"}'.encode('cp1252'))
        self.assertEqual(update._get_github_repo_from_config(),
                         update.DEFAULT_GITHUB_REPO)

    def test_but_one_in_utf_8_is_read_as_it_was_written(self):
        """Including what is not ASCII - wherever the check runs."""
        with open('config.json', 'w', encoding='utf-8') as handle:
            handle.write('{"update": {"github_repo": "jörg/fork"}}')
        self.assertEqual(update._get_github_repo_from_config(), "jörg/fork")

    def test_a_config_that_is_not_an_object_at_all(self):
        with open('config.json', 'w', encoding='utf-8') as handle:
            handle.write('[1, 2, 3]')
        self.assertEqual(update._get_github_repo_from_config(),
                         update.DEFAULT_GITHUB_REPO)

    @unittest.mock.patch('update.requests.get')
    def test_the_check_now_reaches_the_network_on_a_fresh_installation(self, mock_get):
        """
        The end of the chain: with a repository to ask, a fresh installation
        makes the request it never used to make, and reports the new version.
        """
        response = unittest.mock.MagicMock()
        response.raise_for_status = unittest.mock.MagicMock()
        response.json.return_value = {"tag_name": "v99.0", "zipball_url": "http://x/z"}
        mock_get.return_value = response

        self.assertEqual(update.check_for_updates("1.0"), (True, "99.0", "http://x/z"))
        asked = mock_get.call_args[0][0]
        self.assertIn(update.DEFAULT_GITHUB_REPO, asked)


class TestFrozenAssetSelection(unittest.TestCase):
    """
    A frozen build has to be offered the published .exe, not the source zip
    that a checkout would unpack. Everything else about check_for_updates()
    stays as it was - the tests above cover the non-frozen path and must keep
    passing unchanged.
    """

    RELEASE = {
        "tag_name": "v99.0",
        "zipball_url": "http://x/source.zip",
        "assets": [
            {"name": "SomethingElse.txt",
             "browser_download_url": "http://x/other.txt"},
            {"name": "TimeControl.exe",
             "browser_download_url": "http://x/TimeControl.exe"},
        ],
    }

    def _release_response(self, payload):
        response = unittest.mock.MagicMock()
        response.raise_for_status = unittest.mock.MagicMock()
        response.json.return_value = payload
        return response

    @unittest.mock.patch('update.is_frozen', return_value=True)
    @unittest.mock.patch('update._get_github_repo_from_config', return_value="u/r")
    @unittest.mock.patch('update.requests.get')
    def test_frozen_build_is_offered_the_executable(self, mock_get, *unused):
        mock_get.return_value = self._release_response(self.RELEASE)

        self.assertEqual(update.check_for_updates("1.0"),
                         (True, "99.0", "http://x/TimeControl.exe"))

    @unittest.mock.patch('update.is_frozen', return_value=False)
    @unittest.mock.patch('update._get_github_repo_from_config', return_value="u/r")
    @unittest.mock.patch('update.requests.get')
    def test_source_install_still_gets_the_zip(self, mock_get, *unused):
        """The asset is there, but a checkout must not be handed an .exe."""
        mock_get.return_value = self._release_response(self.RELEASE)

        self.assertEqual(update.check_for_updates("1.0"),
                         (True, "99.0", "http://x/source.zip"))

    @unittest.mock.patch('update.is_frozen', return_value=True)
    @unittest.mock.patch('update._get_github_repo_from_config', return_value="u/r")
    @unittest.mock.patch('update.requests.get')
    def test_release_without_the_asset_offers_nothing(self, mock_get, *unused):
        """
        Releases made before the Windows build existed carry no .exe, and one
        whose build failed carries none either. Offering the source zip to a
        frozen build instead would download something it cannot install.
        """
        payload = dict(self.RELEASE, assets=[
            {"name": "notes.txt", "browser_download_url": "http://x/notes.txt"}])
        mock_get.return_value = self._release_response(payload)

        self.assertEqual(update.check_for_updates("1.0"), (False, None, None))

    @unittest.mock.patch('update.is_frozen', return_value=True)
    @unittest.mock.patch('update._get_github_repo_from_config', return_value="u/r")
    @unittest.mock.patch('update.requests.get')
    def test_release_with_no_assets_key_at_all(self, mock_get, *unused):
        payload = {"tag_name": "v99.0", "zipball_url": "http://x/source.zip"}
        mock_get.return_value = self._release_response(payload)

        self.assertEqual(update.check_for_updates("1.0"), (False, None, None))


class TestDownloadingTheExecutable(unittest.TestCase):
    """
    Whatever this download produces is about to take the place of the user's
    working program, so the checks around it are the point of the exercise -
    not the download itself.
    """

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.here = self._dir.name
        self.target = os.path.join(self.here, "TimeControl.exe")
        # A stand-in for a real build: the two bytes every Windows executable
        # starts with, padded past the size floor.
        self.build = b"MZ" + b"\0" * (update.MIN_EXE_BYTES + 10)
        self.digest = hashlib.sha256(self.build).hexdigest()
        self.addCleanup(self._dir.cleanup)

    def _path(self, name):
        return os.path.join(self.here, name)

    def _exists(self, name):
        return os.path.exists(self._path(name))

    @unittest.mock.patch('update.requests.get')
    def test_verified_download_is_left_ready_for_the_next_start(self, mock_get):
        mock_get.side_effect = _fake_github(self.build, checksum=self.digest)

        self.assertTrue(update.download_exe_update("http://x/TimeControl.exe", self.target))

        self.assertTrue(self._exists(update.PENDING_EXE))
        with open(self._path(update.PENDING_EXE), 'rb') as handle:
            self.assertEqual(handle.read(), self.build)
        self.assertFalse(self._exists(update.PARTIAL_EXE),
                         "the in-flight name must not survive a finished download")
        self.assertTrue(update.pending_exe_update(self.target))

    @unittest.mock.patch('update.requests.get')
    def test_a_checksum_that_does_not_match_is_refused(self, mock_get):
        mock_get.side_effect = _fake_github(self.build, checksum="0" * 64)

        self.assertFalse(update.download_exe_update("http://x/TimeControl.exe", self.target))

        self.assertFalse(self._exists(update.PENDING_EXE))
        self.assertFalse(self._exists(update.PARTIAL_EXE))

    @unittest.mock.patch('update.requests.get')
    def test_a_truncated_download_is_refused(self, mock_get):
        """
        The give-away for a transfer that stopped early, and the case a
        checksum alone would not catch on a release that publishes none.
        """
        short = b"MZ" + b"\0" * 100
        mock_get.side_effect = _fake_github(short, checksum=hashlib.sha256(short).hexdigest())

        self.assertFalse(update.download_exe_update("http://x/TimeControl.exe", self.target))

        self.assertFalse(self._exists(update.PENDING_EXE))
        self.assertFalse(self._exists(update.PARTIAL_EXE))

    @unittest.mock.patch('update.requests.get')
    def test_something_that_is_not_a_program_is_refused(self, mock_get):
        """
        An error page or a redirect notice can arrive with a 200 and the right
        sort of size. It just does not start the way an executable does.
        """
        page = b"<!DOCTYPE html><html>Not Found" + b" " * update.MIN_EXE_BYTES
        mock_get.side_effect = _fake_github(page, checksum=hashlib.sha256(page).hexdigest())

        self.assertFalse(update.download_exe_update("http://x/TimeControl.exe", self.target))

        self.assertFalse(self._exists(update.PENDING_EXE))

    @unittest.mock.patch('update.requests.get')
    def test_a_release_without_a_checksum_still_updates(self, mock_get):
        """
        Releases predating the published checksum have none. Refusing those
        would strand anyone on an older build; the size and format checks
        still run.
        """
        mock_get.side_effect = _fake_github(self.build, checksum_status=404)

        self.assertTrue(update.download_exe_update("http://x/TimeControl.exe", self.target))
        self.assertTrue(self._exists(update.PENDING_EXE))

    @unittest.mock.patch('update.requests.get')
    def test_a_failed_transfer_leaves_nothing_behind(self, mock_get):
        def fake_get(url, *unused_args, **unused_kwargs):
            if url.endswith(update.CHECKSUM_SUFFIX):
                response = unittest.mock.MagicMock()
                response.status_code = 404
                return response
            raise requests.exceptions.ConnectionError("no route to host")
        mock_get.side_effect = fake_get

        self.assertFalse(update.download_exe_update("http://x/TimeControl.exe", self.target))

        self.assertFalse(self._exists(update.PENDING_EXE))
        self.assertFalse(self._exists(update.PARTIAL_EXE))

    @unittest.mock.patch('update.requests.get')
    def test_a_transfer_that_dies_midway_leaves_nothing_behind(self, mock_get):
        """
        The partial file is written before anything goes wrong, so this is the
        case where cleanup actually has work to do.
        """
        def dying_chunks(chunk_size=1):
            yield b"MZ" + b"\0" * 4096
            raise requests.exceptions.ChunkedEncodingError("connection reset")

        def fake_get(url, *unused_args, **unused_kwargs):
            response = unittest.mock.MagicMock()
            if url.endswith(update.CHECKSUM_SUFFIX):
                response.status_code = 404
                return response
            response.raise_for_status = unittest.mock.MagicMock()
            response.iter_content = dying_chunks
            return response
        mock_get.side_effect = fake_get

        self.assertFalse(update.download_exe_update("http://x/TimeControl.exe", self.target))

        self.assertFalse(self._exists(update.PARTIAL_EXE),
                         "a half-written download must not be left lying around")
        self.assertFalse(self._exists(update.PENDING_EXE))

    @unittest.mock.patch('update.requests.get')
    def test_the_pending_name_appears_only_once_the_file_has_been_checked(self, mock_get):
        """
        The reason the download carries a name of its own while in flight.
        Cleanup covers the errors we can catch, but not a machine losing power
        or a process being killed - and whatever is sitting under the pending
        name at the next start gets swapped in without further questions.
        """
        midway = []

        def watched_chunks(chunk_size=1):
            yield b"MZ" + b"\0" * 4096
            midway.append(sorted(os.listdir(self.here)))
            yield b"\0" * update.MIN_EXE_BYTES

        def fake_get(url, *unused_args, **unused_kwargs):
            response = unittest.mock.MagicMock()
            if url.endswith(update.CHECKSUM_SUFFIX):
                response.status_code = 404
                return response
            response.raise_for_status = unittest.mock.MagicMock()
            response.iter_content = watched_chunks
            return response
        mock_get.side_effect = fake_get

        self.assertTrue(update.download_exe_update("http://x/TimeControl.exe", self.target))

        self.assertEqual(len(midway), 1, "the watcher never ran")
        self.assertIn(update.PARTIAL_EXE, midway[0])
        self.assertNotIn(update.PENDING_EXE, midway[0],
                         "an unchecked download must never carry the name the "
                         "next start swaps in")
        self.assertTrue(self._exists(update.PENDING_EXE))


class TestSwappingTheExecutable(unittest.TestCase):
    """
    The swap itself: rename the running image aside, move the download into
    its place. Windows refuses the overwrite this avoids, and permits the
    rename it relies on - established on a real runner, see
    .github/workflows/probe-windows-selfupdate.yaml, in the git history.
    """

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.here = self._dir.name
        self.target = os.path.join(self.here, "TimeControl.exe")
        self._write(self.target, b"the running build")
        self.addCleanup(self._dir.cleanup)

    def _write(self, path, content):
        with open(path, 'wb') as handle:
            handle.write(content)

    def _path(self, name):
        return os.path.join(self.here, name)

    def _read(self, name):
        with open(self._path(name), 'rb') as handle:
            return handle.read()

    def _stage(self, content=b"the new build"):
        self._write(self._path(update.PENDING_EXE), content)

    def test_nothing_waiting_means_nothing_happens(self):
        """
        This runs at every single start, so "nothing to do" has to be free of
        side effects. Without the check up front the executable would be
        renamed aside and back again on each launch, opening the one window
        in which a crash leaves the user with no program at all - for an
        update that was never even downloaded.
        """
        with unittest.mock.patch('update.os.replace') as replace:
            self.assertFalse(update.install_exe_update(self.target))
            replace.assert_not_called()

        self.assertEqual(self._read("TimeControl.exe"), b"the running build")

    def test_the_download_takes_the_place_of_the_running_build(self):
        self._stage()

        self.assertTrue(update.install_exe_update(self.target))

        self.assertEqual(self._read("TimeControl.exe"), b"the new build")
        self.assertEqual(self._read(update.PREVIOUS_EXE), b"the running build")
        self.assertFalse(os.path.exists(self._path(update.PENDING_EXE)))

    def test_only_one_step_back_is_kept(self):
        """
        Keeping a chain of old builds would fill the user's folder with
        forty-megabyte files nobody asked for.
        """
        self._write(self._path(update.PREVIOUS_EXE), b"a much older build")
        self._stage()

        self.assertTrue(update.install_exe_update(self.target))

        self.assertEqual(self._read(update.PREVIOUS_EXE), b"the running build")

    def test_a_failed_swap_leaves_the_old_version_in_place(self):
        """
        Between the two moves nothing carries the application's name. If the
        second fails the first has to be undone - a failed update must leave
        the user with their old program, not with no program.
        """
        self._stage()
        calls = []
        real_replace = os.replace

        def replace_that_fails_the_second_time(src, dst):
            calls.append((src, dst))
            if len(calls) == 2:
                raise OSError("the volume went away")
            return real_replace(src, dst)

        with unittest.mock.patch('update.os.replace',
                                 side_effect=replace_that_fails_the_second_time):
            self.assertFalse(update.install_exe_update(self.target))

        self.assertTrue(os.path.exists(self.target),
                        "the application must still answer to its own name")
        self.assertEqual(self._read("TimeControl.exe"), b"the running build")

    def test_rolling_back_restores_the_previous_build(self):
        self._write(self._path(update.PREVIOUS_EXE), b"the build before")

        self.assertTrue(update.restore_previous_exe(self.target))

        self.assertEqual(self._read("TimeControl.exe"), b"the build before")
        self.assertEqual(self._read(update.REJECTED_EXE), b"the running build")
        self.assertFalse(os.path.exists(self._path(update.PREVIOUS_EXE)))

    def test_rolling_back_with_nothing_to_roll_back_to(self):
        """
        Nothing to restore has to mean nothing moves - not a shuffle that
        happens to end up where it started by way of an error path, which
        would rename the running executable for no reason and report the
        miss as a filesystem error rather than as the plain absence it is.
        """
        with unittest.mock.patch('update.os.replace') as replace:
            self.assertFalse(update.restore_previous_exe(self.target))
            replace.assert_not_called()

        self.assertEqual(self._read("TimeControl.exe"), b"the running build")

    def test_leftovers_are_cleared_but_the_rollback_is_kept(self):
        """
        The rolled-back build is kept at the time because it is still running,
        and a download can be cut off mid-transfer; by the next start neither
        is any use. The copy the last update renamed aside is a different
        matter - that one is the rollback, and clearing it here would quietly
        remove the user's way back.
        """
        self._write(self._path(update.REJECTED_EXE), b"a build we rejected")
        self._write(self._path(update.PARTIAL_EXE), b"half a download")
        self._write(self._path(update.PREVIOUS_EXE), b"the version before")

        update.clear_update_leftovers(self.target)

        self.assertFalse(os.path.exists(self._path(update.REJECTED_EXE)))
        self.assertFalse(os.path.exists(self._path(update.PARTIAL_EXE)))
        self.assertEqual(self._read(update.PREVIOUS_EXE), b"the version before",
                         "the rollback must survive the tidying up")

    def test_discarding_what_is_not_there_is_not_an_error(self):
        update.clear_update_leftovers(self.target)


class TestRelaunchingAfterTheSwap(unittest.TestCase):
    """
    The last step, and the one that took three rounds on a Windows runner to
    get right. A onefile build unpacks itself into a temporary directory and
    names it to the second stage through the environment; a frozen process
    starting its own image hands those variables on, so the new process skips
    unpacking and reads from a directory belonging to the process it is
    replacing - out of an archive the swap has just renamed. It dies at once.

    Measured on the runner: plain, detached, and waiting around before exiting
    all failed. Stripping the variables was the only thing that worked, with
    or without detaching. See probe-windows-selfupdate.yaml in the git history.
    """

    def test_pyinstaller_handover_variables_are_stripped(self):
        environment = {"_MEIPASS2": "/tmp/_MEI123",
                       "_PYI_ARCHIVE_FILE": "C:\\TimeControl.exe",
                       "_PYI_APPLICATION_HOME_DIR": "/tmp/_MEI123",
                       "PATH": "/usr/bin",
                       "HOME": "/home/somebody"}

        with unittest.mock.patch.dict('update.os.environ', environment, clear=True):
            clean = update._clean_environment()

        self.assertEqual(clean, {"PATH": "/usr/bin", "HOME": "/home/somebody"})

    # An absolute path on either platform, and one abspath leaves alone. A
    # literal "/apps/TimeControl.exe" is neither: on Windows that names the
    # current drive's root, so abspath returns "D:\apps\TimeControl.exe" and
    # the comparison fails for a reason that has nothing to do with what is
    # being tested. This is where that went wrong once.
    EXE = os.path.abspath(os.path.join(tempfile.gettempdir(), "TimeControl.exe"))

    def test_the_replacement_is_started_without_them(self):
        environment = {"_MEIPASS2": "/tmp/_MEI123", "PATH": "/usr/bin"}

        with unittest.mock.patch.dict('update.os.environ', environment, clear=True):
            with unittest.mock.patch('update.subprocess.Popen') as popen:
                self.assertTrue(update.relaunch_frozen(self.EXE))

        popen.assert_called_once()
        argv, keywords = popen.call_args
        self.assertEqual(argv[0], [self.EXE])
        self.assertNotIn("_MEIPASS2", keywords["env"],
                         "the new process must not be told it is already unpacked")
        self.assertEqual(keywords["env"]["PATH"], "/usr/bin",
                         "the rest of the environment has to survive")

    def test_a_relative_name_is_resolved_before_launching(self):
        """
        Popen resolves a relative path against the working directory, and a
        frozen build chdir's to its own folder at startup - so a relative
        name would mean different files at different moments. Checked with
        isabs rather than against a spelling, because what "absolute" looks
        like is exactly what differs between the two platforms this runs on.
        """
        with unittest.mock.patch('update.subprocess.Popen') as popen:
            update.relaunch_frozen(os.path.join("sub", "TimeControl.exe"))

        self.assertTrue(os.path.isabs(popen.call_args[0][0][0]),
                        popen.call_args[0][0][0])

    def test_a_relaunch_that_cannot_start_says_so(self):
        """
        The caller exits on True, so a quiet failure here would close the
        application with nothing to take its place.
        """
        with unittest.mock.patch('update.subprocess.Popen',
                                 side_effect=OSError("no such file")):
            self.assertFalse(update.relaunch_frozen(self.EXE))


class TestAskingToBeStartedAgain(unittest.TestCase):
    """
    Nothing in update.py can restart the application, and it no longer tries.

    Both of the functions below used to end with

        os.execv(sys.executable, ['python'] + sys.argv)

    which came from TimeTrackerCLI.py, where sys.argv really was the command
    line that started the program. That file is gone. Every caller left runs
    inside the Streamlit script process, and Streamlit replaces sys.argv on
    the way in with just the script's own path (its web/bootstrap.py:
    `sys.argv = [main_script_path, *args]`). So the line re-executed

        python sl/SL_Menu.py

    - the script with no Streamlit server around it. Session state does not
    work there, and the run died on the first widget that reads it, which is
    the traceback in issue #572. It also took the Streamlit server with it,
    because execv replaces the process rather than starting another.
    """

    def test_the_module_never_re_executes_a_command_line(self):
        """
        Read from the syntax tree, not the text: the comment that explains
        all this names sys.argv, and a grep would find its own explanation.
        """
        with open(update.__file__, encoding='utf-8') as handle:
            tree = ast.parse(handle.read(), update.__file__)
        found = [(node.attr, node.lineno) for node in ast.walk(tree)
                 if isinstance(node, ast.Attribute)
                 and node.attr in ('execv', 'execve', 'execvp', 'argv')]
        self.assertEqual(found, [], 'update.py cannot know how the application '
                                    'was started, so it must not act on a guess')

    def test_the_request_cannot_be_confused_with_an_ordinary_ending(self):
        self.assertNotIn(update.RESTART_EXIT_CODE, (0, 1, 2, None),
                         'a plain success or failure must not read as a restart')
        self.assertGreater(update.RESTART_EXIT_CODE, 0)

    def test_requesting_a_restart_ends_the_process_with_that_code(self):
        with unittest.mock.patch('update.os._exit') as ended:
            with unittest.mock.patch('update.sys.stdout') as out:
                update.request_restart()
        ended.assert_called_once_with(update.RESTART_EXIT_CODE)
        out.flush.assert_called_once_with()

    # --- apply_update: stage it, do not install it here -------------------

    def _apply(self, exists, frozen=False, downloaded=True):
        with unittest.mock.patch('update.is_frozen', return_value=frozen), \
             unittest.mock.patch('update.os.path.exists', return_value=exists), \
             unittest.mock.patch('update.download_update',
                                 return_value=downloaded) as download, \
             unittest.mock.patch('update.download_exe_update') as download_exe, \
             unittest.mock.patch('update.install_update') as install:
            asked = update.apply_update('https://example.invalid/x.zip')
        return asked, download, download_exe, install

    def test_a_source_update_is_downloaded_and_left_for_the_next_start(self):
        """
        Unpacking the zip over the .py files of the process running them is
        the one thing this cannot do safely - and does not have to, because
        the launcher already installs a waiting update.zip on its way in.
        """
        asked, download, _exe, install = self._apply(exists=False)
        self.assertTrue(asked, 'the application has to restart to pick it up')
        download.assert_called_once()
        install.assert_not_called()

    def test_an_update_already_downloaded_is_not_fetched_again(self):
        asked, download, _exe, install = self._apply(exists=True)
        self.assertTrue(asked)
        download.assert_not_called()
        install.assert_not_called()

    def test_a_failed_download_leaves_the_application_where_it_is(self):
        asked, _download, _exe, install = self._apply(exists=False, downloaded=False)
        self.assertFalse(asked, 'restarting would gain nothing and cost the session')
        install.assert_not_called()

    def test_a_frozen_build_only_fetches_and_stays_put(self):
        """Its swap needs a start with no second process on the same image."""
        asked, download, download_exe, install = self._apply(exists=False, frozen=True)
        self.assertFalse(asked)
        download_exe.assert_called_once()
        download.assert_not_called()
        install.assert_not_called()


class TestRollingBackAsksForTheSameThing(unittest.TestCase):
    """
    The rollback button had the identical defect, unreported: it also called
    into update.py and also ended in that execv. Restoring the files is only
    half of it - the code already in memory is still the version being rolled
    back from, so until the application starts again nothing has changed for
    the user.
    """

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.previous = os.getcwd()
        os.chdir(self.home)
        self.addCleanup(shutil.rmtree, self.home, True)
        self.addCleanup(os.chdir, self.previous)

    def _backup(self, files):
        with zipfile.ZipFile('prev-version.zip', 'w') as archive:
            for name, body in files.items():
                archive.writestr('TimeControl-old/' + name, body)

    def test_a_restore_says_the_application_has_to_start_again(self):
        self._backup({'marker.py': 'VERSION = "old"\n'})
        self.assertTrue(update.restore_previous_version())
        with open(os.path.join(self.home, 'marker.py'), encoding='utf-8') as f:
            self.assertEqual(f.read(), 'VERSION = "old"\n')
        self.assertFalse(os.path.exists('prev-version.zip'),
                         'a consumed backup is removed, as before')

    def test_the_user_s_data_is_still_left_alone(self):
        with open(os.path.join(self.home, 'data.json'), 'w', encoding='utf-8') as f:
            f.write('{"mine": true}')
        self._backup({'data.json': '{"theirs": true}'})
        self.assertTrue(update.restore_previous_version())
        with open(os.path.join(self.home, 'data.json'), encoding='utf-8') as f:
            self.assertEqual(f.read(), '{"mine": true}')

    def test_nothing_to_restore_asks_for_no_restart(self):
        self.assertFalse(update.restore_previous_version())

    def test_a_broken_backup_asks_for_no_restart(self):
        """Restarting into a half-written checkout is worse than not starting."""
        with open(os.path.join(self.home, 'prev-version.zip'), 'wb') as f:
            f.write(b'this is not a zip')
        self.assertFalse(update.restore_previous_version())


class TestRememberingARollback(unittest.TestCase):
    """
    Issue #597. A source checkout updates itself - downloads on the way out,
    installs on the way in - and neither half knew about a rollback. The
    version somebody had just rolled back from came back at the next start,
    unasked. So the rollback now leaves a note, and both halves read it.

    The note belongs to the installation, beside update.zip, so these tests
    keep it in a scratch directory simply by working in one.
    """

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)

    def _backup(self):
        with zipfile.ZipFile('prev-version.zip', 'w') as archive:
            archive.writestr('TimeControl-old/marker.py', 'VERSION = "old"\n')

    def test_a_rollback_remembers_what_it_rolled_back_from(self):
        self._backup()
        self.assertTrue(update.restore_previous_version(rolled_back_from='4.25'))
        self.assertEqual(update.declined_version(), '4.25')
        self.assertTrue(os.path.exists(os.path.join(self.home, update.DECLINED_UPDATE_FILE)))

    def test_the_note_survives_the_next_update(self):
        """
        An update unpacks the release over the installation, and a rollback
        unpacks the backup the update made. Neither may carry the note.
        """
        update.remember_declined_version('4.25')
        with zipfile.ZipFile(update.UPDATE_ZIP_FILE, 'w') as archive:
            archive.writestr('Owner-TimeControl-abc/tt/TimeTracker.py', '    VERSION = "4.26"\n')
        update.install_update()
        self.assertEqual(update.declined_version(), '4.25')
        with zipfile.ZipFile('prev-version.zip') as backup:
            self.assertNotIn(update.DECLINED_UPDATE_FILE,
                             [os.path.basename(name) for name in backup.namelist()])

    def test_and_is_never_committed(self):
        with open(os.path.join(os.path.dirname(update.__file__), '.gitignore'),
                  encoding='utf-8') as handle:
            self.assertIn(update.DECLINED_UPDATE_FILE, handle.read().split())

    def test_a_rollback_that_failed_declines_nothing(self):
        self.assertFalse(update.restore_previous_version(rolled_back_from='4.25'))
        self.assertIsNone(update.declined_version())
        with open('prev-version.zip', 'wb') as handle:
            handle.write(b'not a zip')
        self.assertFalse(update.restore_previous_version(rolled_back_from='4.25'))
        self.assertIsNone(update.declined_version())

    def test_a_caller_that_does_not_say_declines_nothing(self):
        self._backup()
        self.assertTrue(update.restore_previous_version())
        self.assertIsNone(update.declined_version())

    def _frozen_installation(self, previous=True):
        here = os.path.join(self.home, 'app')
        os.makedirs(here)
        files = [('TimeControl.exe', b'new')] + ([(update.PREVIOUS_EXE, b'old')] if previous else [])
        for name, body in files:
            with open(os.path.join(here, name), 'wb') as handle:
                handle.write(body)
        return os.path.join(here, 'TimeControl.exe')

    def test_the_frozen_build_remembers_it_too(self):
        target = self._frozen_installation()
        self.assertTrue(update.restore_previous_exe(target, rolled_back_from='4.25'))
        self.assertEqual(update.declined_version(), '4.25')

    def test_but_not_when_its_rollback_failed(self):
        self.assertFalse(update.restore_previous_exe(self._frozen_installation(previous=False),
                                                     rolled_back_from='4.25'))
        self.assertIsNone(update.declined_version())

    def test_nor_when_the_second_rename_failed(self):
        target = self._frozen_installation()
        real = os.replace
        calls = []

        def second_fails(source, destination):
            calls.append(source)
            if len(calls) == 2:
                raise OSError('locked')
            return real(source, destination)
        with unittest.mock.patch('update.os.replace', side_effect=second_fails):
            self.assertFalse(update.restore_previous_exe(target, rolled_back_from='4.25'))
        self.assertIsNone(update.declined_version())

    def test_writing_the_note_says_whether_it_worked(self):
        self.assertTrue(update.remember_declined_version('4.25'))
        self.assertFalse(update.remember_declined_version(None))
        self.assertFalse(update.remember_declined_version(''))
        self.assertEqual(update.declined_version(), '4.25')

    def test_a_note_half_written_leaves_the_last_one_standing(self):
        update.remember_declined_version('4.25')

        def interrupted(data, handle):
            handle.write('{"vers')
            raise OSError('disk full')
        with unittest.mock.patch('update.json.dump', side_effect=interrupted):
            self.assertFalse(update.remember_declined_version('4.26'))
        self.assertEqual(update.declined_version(), '4.25')
        self.assertFalse(os.path.exists(update.DECLINED_UPDATE_FILE + '.tmp'))

    def test_only_the_last_rollback_counts(self):
        update.remember_declined_version('4.25')
        update.remember_declined_version('4.26')
        self.assertFalse(update.is_declined('4.25'))
        self.assertTrue(update.is_declined('4.26'))

    def test_versions_are_compared_as_versions(self):
        """The release is tagged v4.25; the application calls itself 4.25."""
        update.remember_declined_version('4.25')
        for same in ('4.25', 'v4.25', '4.25.0'):
            with self.subTest(version=same):
                self.assertTrue(update.is_declined(same))
        for other in ('4.26', '4.2', '4.250', '4.25.1', None, ''):
            with self.subTest(version=other):
                self.assertFalse(update.is_declined(other))

    def test_and_as_text_when_they_are_not_versions(self):
        update.remember_declined_version('4.25-custom')
        self.assertTrue(update.is_declined('v4.25-custom'))
        self.assertFalse(update.is_declined('4.26-custom'))

    def test_with_no_note_nothing_is_declined(self):
        self.assertFalse(update.is_declined('4.25'))

    def test_asking_for_it_takes_the_note_away(self):
        update.remember_declined_version('4.25')
        self.assertTrue(update.forget_declined_version())
        self.assertFalse(update.is_declined('4.25'))
        self.assertTrue(update.forget_declined_version(), 'nothing there is gone too')

    def test_a_note_that_will_not_go_is_reported(self):
        """Then the update the user asked for would be discarded at the restart."""
        update.remember_declined_version('4.25')
        with unittest.mock.patch('update.os.remove', side_effect=PermissionError('locked')):
            self.assertFalse(update.forget_declined_version())

    def test_a_note_that_cannot_be_written_does_not_fail_the_rollback(self):
        """A rollback that worked must not be reported as one that failed."""
        os.makedirs(update.DECLINED_UPDATE_FILE + '.tmp')
        self.assertFalse(update.remember_declined_version('4.25'))
        self._backup()
        self.assertTrue(update.restore_previous_version(rolled_back_from='4.25'))

    def test_a_note_that_cannot_be_read_declines_nothing(self):
        """It is read at every start; whatever is in it, the start goes on."""
        for body in ('not json', '[]', '{"version": 425}', '{"version": ""}',
                     '[' * 100000 + ']' * 100000):
            with self.subTest(body=body[:20]):
                with open(update.DECLINED_UPDATE_FILE, 'w', encoding='utf-8') as handle:
                    handle.write(body)
                self.assertIsNone(update.declined_version())
                self.assertFalse(update.is_declined('4.25'))


class TestWhatTheBackupBeforeAnUpdateLeavesOut(unittest.TestCase):
    """
    install_update() zips the installation before it unpacks a release over
    it, for restore_previous_version() to unpack again. What is the user's
    rather than the code's stays out of it. Run in a scratch directory, as
    the installation is the working directory.
    """

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)

    def test_the_pictures_in_the_notes(self):
        """
        Issue #683: they are kept in a folder named media beside data.json,
        which is here unless configured otherwise. Zipped, every update would
        copy all of them once more, and a rollback would bring back pictures
        deleted since.
        """
        picture = os.path.join('media', 'image-20261217-143005-a1b2c3.png')
        os.makedirs('media')
        with open(picture, 'wb') as handle:
            handle.write(b'\x89PNG\r\n\x1a\n' + bytes(40))
        # As bytes: Windows would write its own line ends.
        with open('marker.py', 'wb') as handle:
            handle.write(b'VERSION = "old"\n')
        with zipfile.ZipFile(update.UPDATE_ZIP_FILE, 'w') as archive:
            archive.writestr('Owner-TimeControl-abc/', '')
            archive.writestr('Owner-TimeControl-abc/marker.py', 'VERSION = "new"\n')
        update.install_update()
        with zipfile.ZipFile('prev-version.zip') as backup:
            names = backup.namelist()
            self.assertEqual(backup.read('marker.py'), b'VERSION = "old"\n')
        self.assertEqual([name for name in names if name.split('/')[0] == 'media'], [])
        with open('marker.py', 'rb') as handle:
            self.assertEqual(handle.read(), b'VERSION = "new"\n')
        # And the update leaves them where they are.
        with open(picture, 'rb') as handle:
            self.assertEqual(handle.read(), b'\x89PNG\r\n\x1a\n' + bytes(40))


class TestWhichVersionIsWaiting(unittest.TestCase):
    """
    An update.zip does not say who wanted it, so the launcher reads which
    version it is from the source inside it.
    """

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)

    def _zip(self, files):
        with zipfile.ZipFile(update.UPDATE_ZIP_FILE, 'w') as archive:
            for name, body in files.items():
                archive.writestr(name, body)

    def test_the_version_the_snapshot_carries(self):
        self._zip({'Owner-TimeControl-abc123/README.md': 'x',
                   'Owner-TimeControl-abc123/tt/TimeTracker.py':
                       'SCHEMA_VERSION = 2\nMIN_DATA_VERSION = "1.0"\n'
                       'class TimeTracker:\n    VERSION = "4.25"  # see "CHANGELOG"\n'})
        self.assertEqual(update.waiting_update_version(), '4.25')

    def test_a_release_from_before_the_tt_package(self):
        self._zip({'Owner-TimeControl-abc123/TimeTracker.py': "    VERSION = '3.9'\n"})
        self.assertEqual(update.waiting_update_version(), '3.9')

    def test_only_the_application_s_own_file_counts(self):
        """Another TimeTracker.py, or a shim that says nothing, comes first in the archive."""
        self._zip({'r/docs/legacy/TimeTracker.py': 'VERSION = "1.0"\n',
                   'r/TimeTracker.py': 'from tt.TimeTracker import *\n',
                   'r/tt/TimeTracker.py': 'VERSION = "4.25"\n'})
        self.assertEqual(update.waiting_update_version(), '4.25')

    def test_a_source_that_is_not_utf_8(self):
        self._zip({'r/tt/TimeTracker.py': b'# caf\xe9\nVERSION = "4.25"\n'})
        self.assertEqual(update.waiting_update_version(), '4.25')

    def test_nobody_can_say(self):
        self.assertIsNone(update.waiting_update_version(), 'no zip at all')
        self._zip({'Owner-TimeControl-abc123/README.md': 'x'})
        self.assertIsNone(update.waiting_update_version(), 'no version in it')
        with open(update.UPDATE_ZIP_FILE, 'wb') as handle:
            handle.write(b'not a zip')
        self.assertIsNone(update.waiting_update_version(), 'not a zip')


if __name__ == "__main__":
    unittest.main()
