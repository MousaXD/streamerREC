"""Pure synthetic regressions for timestamp-preserving analytics."""
import unittest

from live_features import clip_samples, like_analytics


class AnalyticsPrecisionTests(unittest.TestCase):
    @staticmethod
    def samples(*points):
        return [{'seconds': seconds, 'total': total, 'room_id': '123'}
                for seconds, total in points]

    def test_exact_coverage_boundary_is_measured(self):
        # Binary float subtraction gives 30.000000000000004 here.
        data = self.samples((2.002, 100), (32.002, 160))
        result = like_analytics(data, 15)
        self.assertEqual(result['covered_seconds'], 30)
        self.assertEqual(result['observed_likes'], 60)
        self.assertEqual(result['average_per_minute'], 120)

    def test_clip_does_not_turn_missing_interval_into_measured_likes(self):
        data = self.samples((10, 100), (40.001, 400))
        for samples in (data, clip_samples(data, 10, 41)):
            result = like_analytics(samples, 15)
            self.assertEqual(result['covered_seconds'], 0)
            self.assertEqual(result['windows'], [])
            self.assertIsNone(result['observed_likes'])
            self.assertIsNone(result['average_per_minute'])

    def test_fractional_clip_preserves_rates_and_measured_zero(self):
        data = self.samples((10.049, 100), (25.051, 250), (25.079, 250))
        original = like_analytics(data, 15)
        clipped = like_analytics(clip_samples(data, 10.0005, 26), 15)
        for key in ('covered_seconds', 'observed_likes', 'average_per_minute'):
            self.assertEqual(original[key], clipped[key])
        self.assertEqual(len(clipped['windows']), 2)
        for before, after in zip(original['windows'], clipped['windows']):
            for key in ('likes', 'per_second', 'per_minute'):
                self.assertEqual(before[key], after[key])
        self.assertEqual(clipped['windows'][1]['likes'], 0)
        self.assertEqual(clipped['windows'][1]['per_minute'], 0)
