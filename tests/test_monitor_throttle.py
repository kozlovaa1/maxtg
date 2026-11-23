import unittest

from monitor_throttle import CrashAlertThrottle


class CrashAlertThrottleTests(unittest.TestCase):
    def test_repeated_crashes_are_reported_at_most_once_per_hour(self):
        throttle = CrashAlertThrottle()
        self.assertTrue(throttle.should_send(100))
        self.assertFalse(throttle.should_send(400))
        self.assertFalse(throttle.should_send(3699))
        self.assertTrue(throttle.should_send(3700))


if __name__ == "__main__":
    unittest.main()
