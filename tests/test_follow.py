import threading
import unittest
from unittest.mock import Mock, call, patch

from kvmfollow.follow import Follower
from kvmfollow.hidpp import HidppError, set_host


class FollowTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock(mouse_pid=33)
        self.follow = Follower(self.backend, 2, {"inputs": {"2": 27, "3": 17}})
        self.active = Mock()
        self.active.wait.return_value = self.active.is_set.return_value = False

    def test_sleeping_mouse_and_lost_command(self):
        self.backend.move.side_effect = [None, HidppError("timeout"), True, True]
        self.backend.mouse_present.return_value = False
        self.follow.move_mouse(3, self.active)
        self.assertEqual(self.backend.move.call_args_list, [call(33, 2, self.active)] * 4)

    def test_reversal_during_hid_read_never_writes(self):
        cancelled = threading.Event()

        def request(dev, feature, fn, params=(), **kw):
            self.assertEqual(fn, 0)
            cancelled.set()
            return bytes([3, 1])

        self.assertFalse(set_host(request, 3, 2, cancelled))

    def test_monitor_bounces_back_during_wake(self):
        self.follow.ddc = Mock(side_effect=["6939", "", "6939", "6939", "", "6929"])
        self.follow.switch_display(17, self.active)
        writes = [c for c in self.follow.ddc.call_args_list if c.args[0] == "set"]
        self.assertEqual(writes, [call("set", "input", "17")] * 2)

    def test_unmapped_channel_cancels_display_without_switching_it(self):
        with patch.object(self.follow, "_start") as start:
            old = self.follow.select(3)
            start.reset_mock()
            self.follow.select(1)
            self.assertTrue(old.is_set())
            start.assert_called_once_with(self.follow.move_mouse, 1)

    def test_late_wake_expires_and_local_return_cancels(self):
        with patch.object(self.follow, "_start") as start:
            self.follow.select(3)
            start.reset_mock()
            self.follow.mouse_arrived()
            start.assert_called_once_with(self.follow.move_mouse, 3)
            start.reset_mock()
            self.follow.started -= 61
            self.follow.mouse_arrived()
            start.assert_not_called()
            self.follow.select(2)
            start.reset_mock()
            self.follow.mouse_arrived()
            start.assert_not_called()

    def test_inactive_port_accepts_return_even_if_read_fails(self):
        from subprocess import CalledProcessError

        self.follow.ddc = Mock(side_effect=[CalledProcessError(1, "get"), "Writing 27", "6939"])
        self.follow.switch_display(27, self.active)
        self.follow.ddc.assert_any_call("set", "input", "27")

    def test_cancelled_linux_wake_does_not_touch_screen(self):
        from kvmfollow.follow import wake_display

        cancelled = threading.Event()
        cancelled.set()
        with patch("kvmfollow.follow.sys.platform", "linux"), patch("kvmfollow.follow.subprocess.run") as run:
            wake_display(cancelled)
            run.assert_not_called()

    def test_linux_wake_rechecks_power_mode(self):
        from kvmfollow.follow import wake_display

        with (
            patch("kvmfollow.follow.sys.platform", "linux"),
            patch("kvmfollow.follow.subprocess.run") as run,
            patch("kvmfollow.follow.subprocess.check_output", side_effect=["i 3", "i 0"]),
        ):
            wake_display(self.active)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0][-3:], ["PowerSaveMode", "i", "0"])
