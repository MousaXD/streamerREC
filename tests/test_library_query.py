"""Pure library pagination tests with synthetic records only."""
import copy
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from recording_library import build_library, query_library, broadcast_key


def fixture(rid, created, **fields):
    return {'id': rid, 'created_at': created, 'status': 'completed',
            'filename': rid + '.mp4', 'platform': 'TikTok',
            'url': 'https://www.tiktok.com/@fixture/live', **fields}


class LibraryQueryTests(unittest.TestCase):
    def test_filters_and_facets_cover_the_entire_eligible_scope(self):
        rows = [
            fixture('one', 10, tags=['News'], collections=['Archive'], stream_title='Straße'),
            fixture('two', 20, tags=['Music'], collections=['Favorites']),
            fixture('three', 30, tags=['News'], collections=['Archive'], account_username='Other'),
        ]
        original = copy.deepcopy(rows)
        result = query_library(iter(rows), q='STRAẞE', tag='News', collection='Archive', page_size=1)
        self.assertEqual(result['recordings'], [rows[0]])
        self.assertIs(result['recordings'][0], rows[0])
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['facets'], {'tags': ['Music', 'News'], 'collections': ['Archive', 'Favorites']})
        self.assertEqual(rows, original)
        self.assertEqual(query_library(rows, q='STRASSE')['total'], 0)
        # The empty filtered page still carries all facet choices.
        empty = query_library(rows, tag='news', page=999, page_size=1)
        self.assertEqual((empty['total'], empty['page'], empty['pages']), (0, 0, 1))
        self.assertEqual(empty['recordings'], [])
        self.assertEqual(empty['facets'], result['facets'])

    def test_search_includes_display_name_labels_and_existing_fields(self):
        row = fixture('recording', 10, account_username='Creator', stream_title='Live title',
                      tags=['Tag A'], collections=['Set B'])
        for q in ('recording.mp4', 'creator', 'tiktok', 'live title', 'tag a', 'set b', 'current name'):
            with self.subTest(q=q):
                self.assertEqual(query_library([row], q=q, display_name=lambda _: 'Current Name')['total'], 1)
        self.assertEqual(query_library([row], q='missing')['total'], 0)

    def test_local_midnight_bounds_and_dst_exclusive_end(self):
        zone = ZoneInfo('America/New_York')
        start = datetime(2026, 3, 8, tzinfo=zone).timestamp()
        end = datetime(2026, 3, 9, tzinfo=zone).timestamp()
        self.assertEqual(end-start, 23*3600)
        rows = [fixture(str(i), t) for i, t in enumerate((start-1, start, end-0.1, end))]
        result = query_library(rows, day_start=start, day_end=end)
        self.assertEqual([r['id'] for r in result['recordings']], ['2', '1'])

    def test_sorting_is_stable_and_unknown_is_not_zero(self):
        rows = [
            fixture('z', 10, viewer_samples=[{'viewers': 0}], duration_seconds=5, last_played_at=200),
            fixture('b', 10, viewer_samples=[{'viewers': 2}, {'viewers': 9}],
                    media_metadata={'duration_seconds': 20}, duration_seconds=5),
            fixture('a', 10, viewer_samples=[{'viewers': 9}], duration_seconds=10, last_played_at=200),
            fixture('new', 20, viewer_samples=[], duration_seconds=None),
        ]
        for sort, expected in (
            ('recent', ['new', 'a', 'b', 'z']),
            ('peak', ['a', 'b', 'z', 'new']),
            ('played', ['a', 'z', 'new', 'b']),
            ('duration', ['b', 'a', 'z', 'new']),
        ):
            with self.subTest(sort=sort):
                for order in (rows, list(reversed(rows))):
                    self.assertEqual([r['id'] for r in query_library(order, sort=sort)['recordings']], expected)

    def test_group_order_and_counts_cross_page_boundaries(self):
        room_a = {'viewer_samples': [{'room_id': '123', 'viewers': 10}]}
        room_b = {'viewer_samples': [{'room_id': '456', 'viewers': 10}]}
        rows = [
            fixture('a1', 10, **room_a), fixture('a2', 50, **room_a),
            fixture('a3', 20, **room_a), fixture('b1', 40, **room_b),
            fixture('clip', 45, is_clip=True, **room_a), fixture('unknown', 30),
            fixture('different_creator', 60, **room_a, url='https://www.tiktok.com/@other/live'),
        ]
        expected = ['different_creator', 'a2', 'a3', 'a1', 'clip', 'b1', 'unknown']
        collected = []
        for page in range(4):
            result = query_library(rows, sort='broadcast', page=page, page_size=2)
            collected.extend(r['id'] for r in result['recordings'])
            self.assertEqual(result['total'], 7)
            self.assertEqual(result['pages'], 4)
            if page in (0, 1):
                self.assertEqual(result['broadcast_counts'][broadcast_key(rows[0])], 3)
        self.assertEqual(collected, expected)
        filtered = query_library(rows, sort='broadcast', q='a2')
        self.assertEqual(filtered['broadcast_counts'], {broadcast_key(rows[0]): 1})

    def test_page_clamps_after_deletion_and_validates_params(self):
        rows = [fixture(str(i), i) for i in range(101)]
        result = query_library(rows, page=999, page_size=100)
        self.assertEqual((result['page'], result['pages'], result['total']), (1, 2, 101))
        self.assertEqual([r['id'] for r in result['recordings']], ['0'])
        self.assertEqual(query_library(rows[:-1], page=1, page_size=100)['page'], 0)
        for kwargs in (
            {'page': -1}, {'page': True}, {'page': 0.5}, {'page_size': 0}, {'page_size': 101},
            {'page_size': True}, {'sort': 'name'}, {'sort': []}, {'q': 'x'*257},
            {'tag': 'x'*65}, {'collection': None}, {'day_start': 10},
            {'day_start': 10, 'day_end': 10}, {'day_start': True, 'day_end': 10},
            {'day_start': 0, 'day_end': float('inf')}, {'day_start': 0, 'day_end': float('nan')},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                query_library(rows, **kwargs)

    def test_account_scope_uses_existing_grouping_and_media_eligibility(self):
        channels = {'reused': {'platform': 'TikTok', 'url': 'https://www.tiktok.com/@new/live'}}
        rows = {
            'old': fixture('old', 10, channel_id='reused', tags=['Old']),
            'new': fixture('new', 20, channel_id='reused', tags=['New'], url=channels['reused']['url']),
            'active': fixture('active', 30, status='recording', tags=['Active']),
            'missing': fixture('missing', 40, tags=['Missing']),
        }
        accounts, members = build_library(channels, rows, lambda r: r['id'] != 'missing')
        self.assertEqual(len(accounts), 2)
        for group in members.values():
            result = query_library(group)
            self.assertEqual(result['total'], 1)
            self.assertEqual(result['facets']['tags'], group[0]['tags'])

    def test_large_synthetic_scope_returns_only_requested_page(self):
        rows = [fixture(f'r{i:05}', i, tags=[f'tag{i%20}']) for i in range(10000)]
        result = query_library(rows, page=100, page_size=48)
        self.assertEqual((result['total'], result['pages'], result['page']), (10000, 209, 100))
        self.assertEqual(len(result['recordings']), 48)
        self.assertEqual(result['recordings'][0]['id'], 'r05199')
        self.assertEqual(len(result['facets']['tags']), 20)
