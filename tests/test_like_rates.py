"""TikTok likes are room totals; rates use only measured same-room intervals."""
import unittest
import time
from unittest.mock import AsyncMock, patch
from live_features import add_like_sample, like_analytics, clip_samples
from tiktok_viewers import parse_room_viewers
import main


class LikeRateTests(unittest.TestCase):
    def test_example_rate_and_weighted_average(self):
        rec={'media_started_at':100}
        for seconds,total in [(108,100),(123,240),(133,290)]:
            self.assertTrue(add_like_sample(rec,total,100+seconds,'123'))
        a=like_analytics(rec['like_samples'],15)
        self.assertEqual(a['peak']['start'],108)
        self.assertEqual(a['peak']['end'],123)
        self.assertEqual(a['peak']['likes'],140)
        self.assertAlmostEqual(a['peak']['per_second'],140/15)
        self.assertEqual(a['peak']['per_minute'],560)
        self.assertEqual(a['observed_likes'],190)
        self.assertEqual(a['average_per_minute'],456)
        self.assertEqual(a['latest_total'],290)

    def test_gaps_resets_room_changes_and_zero(self):
        rec={'media_started_at':100}
        for t,n,room in [(0,100,'1'),(15,100,'1'),(60,300,'1'),(75,5,'1'),(90,20,'1'),(105,40,'2')]:
            add_like_sample(rec,n,100+t,room)
        a=like_analytics(rec['like_samples'],15)
        self.assertEqual([w['likes'] for w in a['windows']],[0,15])
        self.assertEqual(a['covered_seconds'],30)
        self.assertEqual(a['observed_likes'],15)
        self.assertEqual(a['average_per_minute'],30)
        self.assertEqual(like_analytics(rec['like_samples'][:1],15)['observed_likes'],None)
        clip=clip_samples(rec['like_samples'],60,90)
        self.assertEqual(like_analytics(clip,15)['observed_likes'],15)

    def test_only_explicit_valid_room_like_count(self):
        for value in (0,240,'240',None,False,-1,'1.2K'):
            out=parse_room_viewers({'data':{'status':2,'id_str':'123','like_count':value,'gift_count':999,'view_count':123}},'123')
            self.assertEqual(out['like_total'],int(value) if value in (0,240,'240') and value is not False else None)
            self.assertIsNone(out['viewer_count'])
        self.assertIsNone(parse_room_viewers({'data':{'status':4,'like_count':240}},'123')['like_total'])
        self.assertIsNone(parse_room_viewers({'data':{'status':2,'id_str':'456','like_count':240}},'123')['like_total'])

    def test_invalid_observations_not_stored(self):
        rec={'media_started_at':100}
        for count,ts,room in [(None,120,'123'),(1,None,'123'),(1,99,'123'),(1,120,''),(False,120,'123')]:
            self.assertFalse(add_like_sample(rec,count,ts,room))
        self.assertTrue(add_like_sample(rec,0,120,'123'))
        self.assertFalse(add_like_sample(rec,5,119,'123'))


class LikeSamplerTests(unittest.IsolatedAsyncioTestCase):
    async def test_likes_persist_even_when_viewers_missing_and_room_changes_rejected(self):
        now=time.time();url='https://www.tiktok.com/@fixture/live'
        ch={'url':url,'recording_id':'r'};rec={'status':'recording','url':url,'media_started_at':now-30,'last_media_at':now,'viewer_samples':[]}
        def info(n,at,room):
            return {'is_live':True,'viewer_count':None,'observed_at':at,'like_total':n,'like_observed_at':at,'room_id':room}
        with patch.object(main,'channels',{'c':ch}),patch.object(main,'recordings',{'r':rec}),patch.object(main,'_save_state'),patch.object(main,'probe_live',AsyncMock(side_effect=[info(100,now-15,'123'),info(240,now,'123'),info(999,now+1,'456')])):
            for _ in range(3): await main._sample_recording_viewers('c','r')
            response=await main.recording_viewers('r')
        self.assertEqual(len(rec['like_samples']),2)
        self.assertEqual(rec['viewer_samples'],[])
        self.assertEqual(response['likes']['peak']['per_minute'],560)
        self.assertNotIn('like_samples',main._public_recording(rec))


class LikeCounterCompatibilityTests(unittest.TestCase):
    def test_nested_count_is_room_scoped_and_primary_has_precedence(self):
        def parse(**data):
            return parse_room_viewers({'data':{'status':2,'id_str':'123',**data}},'123')
        nested=parse(stats={'id_str':'123','like_count':'240','gift_uv_count':99})
        self.assertEqual((nested['like_total'],nested['like_field']),(240,'stats.like_count'))
        self.assertEqual(nested['like_observed_at'],nested['observed_at'])
        self.assertEqual(parse(like_count=0,stats={'like_count':240})['like_total'],0)
        self.assertIsNone(parse(stats={'id_str':'456','like_count':240})['like_total'])
        self.assertIsNone(parse(stats={'gift_uv_count':240,'fan_ticket':999})['like_total'])

    def test_switching_counter_fields_does_not_create_false_spikes(self):
        rec={'media_started_at':100}
        for t,n,field in [(0,100,'like_count'),(15,120,'like_count'),(30,8000,'stats.like_count'),(45,8030,'stats.like_count')]:
            self.assertTrue(add_like_sample(rec,n,100+t,'123',field=field))
        a=like_analytics(rec['like_samples'],15)
        self.assertEqual([w['likes'] for w in a['windows']],[20,30])
        self.assertEqual(a['peak']['per_minute'],120)
        self.assertEqual(a['observed_likes'],50)
