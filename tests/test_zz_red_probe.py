"""Temporary: proves that one failing test turns the required check red."""
import unittest


class RedProbe(unittest.TestCase):
    def test_fails_on_purpose(self):
        self.fail("temporary probe")
