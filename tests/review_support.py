"""Shared harness for the calibration / reel-retention / recheck scenario."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.scenario import load_steps
from tests import FIXTURE_DIRECTORY

REVIEW_SCENARIO = load_steps(FIXTURE_DIRECTORY / "review_scenario.json")
PLAN_ID = "retention-20261209"


class ReviewWorkbench(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "review.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

    def step(self, action):
        return next(step for step in REVIEW_SCENARIO if step.action == action)

    def dispatch(self, action, data=None):
        if data is None:
            data = self.step(action).data
        return self.app.dispatch(action, data)[0]

    def play_through(self, action):
        """Play scenario steps up to and including ``action``."""
        result = None
        for step in REVIEW_SCENARIO:
            result = self.app.dispatch(step.action, step.data)[0]
            if step.action == action:
                break
        return result

    def play_all(self):
        results = {}
        for step in REVIEW_SCENARIO:
            results[step.action] = self.app.dispatch(step.action, step.data)[0]
        return results
