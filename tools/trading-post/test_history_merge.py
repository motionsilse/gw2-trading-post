import unittest
from long_history import merge_observations


class HostedHistory(unittest.TestCase):
    def test_new_app_seed_with_missing_days_and_stale_overlaps(self):
        points = [[10,101,110,15,14], [12,80,90,6,9], [15,190,200,3,2]]
        saved = [(11,'[120,130,9,7]'),(12,'[130,140,5,4]')]
        merge_observations(points,saved,15,[200,210,2,1])
        self.assertEqual(points,[[10,101,110,15,14],[11,120,130,9,7],
                                 [12,130,140,5,4],[15,200,210,2,1]])

    def test_new_item_starts_with_first_observation(self):
        points = []
        merge_observations(points,[],15,[0,4,0,1])
        self.assertEqual(points,[[15,0,4,0,1]])
