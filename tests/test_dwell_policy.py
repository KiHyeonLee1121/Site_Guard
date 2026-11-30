import unittest

from siteguard.config import load
from siteguard.engine.state_machine import TrackState


class UnifiedDwellTests(unittest.TestCase):
    def setUp(self):
        self.policy = load()["policy"]

    def test_people_and_dogs_in_each_warning_roi_wait_one_second(self):
        for name in ("person", "dog"):
            for roi, level, kind in ((2, 1, "warning"), (3, 2, "critical")):
                with self.subTest(name=name, roi=roi):
                    state = TrackState(1, name, self.policy)
                    for now in (0, .25, .5, .75, .999):
                        self.assertFalse(state.update(now, roi))
                        self.assertEqual(state.level, 0)
                    events = state.update(1.0, roi)
                    self.assertEqual([event.kind for event in events], [kind])
                    self.assertEqual(state.level, level)
                    self.assertAlmostEqual(state.status().dwell, 1.0)

    def test_transition_to_core_starts_a_new_one_second_dwell(self):
        state = TrackState(1, "person", self.policy)
        for now in (0, .5, 1.0):
            state.update(now, 2)
        self.assertEqual(state.level, 1)
        for now in (1.1, 1.6, 2.099):
            self.assertFalse(state.update(now, 3))
            self.assertEqual(state.level, 1)
        self.assertEqual(state.update(2.1, 3)[0].kind, "critical")

    def test_crossing_between_rois_does_not_pool_subthreshold_dwell(self):
        state = TrackState(1, "dog", self.policy)
        for now in (0, .4, .8):
            state.update(now, 2)
        for now in (.9, 1.3, 1.7):
            state.update(now, 3)
        self.assertEqual(state.level, 0)

    def test_long_unobserved_gap_cannot_satisfy_critical_dwell(self):
        state = TrackState(1, "person", self.policy)
        for now, roi in ((0, 3), (.4, 3), (.5, None), (2.0, 3), (2.4, 3)):
            self.assertFalse(state.update(now, roi))
        self.assertEqual(state.level, 0)
        self.assertAlmostEqual(state.timer.seconds, .8)
        self.assertEqual(state.update(2.6, 3)[0].kind, "critical")

    def test_roi_one_remains_observation_only(self):
        state = TrackState(1, "person", self.policy)
        for index in range(25):
            self.assertFalse(state.update(index * .25, 1))
        self.assertEqual(state.level, 0)

    def test_policy_rejects_zero_dwell_thresholds(self):
        for override in ({"critical_dwell": 0.0}, {"dwell": {"person": 0.0}}, {"dwell": {"dog": 0.0}}):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "policy timing"):
                load(overrides={"policy": override})


if __name__ == "__main__":
    unittest.main()
