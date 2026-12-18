"""End-to-end generated media through the operator's documented CLI."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT=Path(__file__).resolve().parents[1]/"scripts"/"review_capture_segments.py"


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "Requires Linux, ffmpeg and ffprobe")
class SegmentReview(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup); self.root=Path(self.tmp.name)
        self.index=self.root/"index.json"
        self.rows={}; self.specs=[]
        self.make("a",1000,450)
        self.make("b",1003,650)

    def make(self,rid,t,hz,sz="64x64"):
        p=self.root/(rid+".mp4")
        completed=subprocess.run(["ffmpeg","-nostdin","-v","error","-f","lavfi","-i","testsrc2=size="+sz+":rate=25",
            "-f","lavfi","-i","sine=frequency="+str(hz)+":sample_rate=48000","-t","1.00",
            "-c:v","libx264","-threads","1","-g","25","-pix_fmt","yuv420p","-c:a","aac","-ac","1",
            "-movflags","+faststart","-n",str(p)],timeout=30,capture_output=True)
        self.assertEqual(completed.returncode,0,completed.stderr.decode()[-400:])
        self.rows[rid]={"id":rid,"status":"completed","url":"https://www.tiktok.com/@fixture/live","platform":"TikTok",
                        "viewer_samples":[{"viewers":0,"seconds":0,"room_id":"123"}],
                        "media_started_at":t,"last_media_at":t+1,"bytes":p.stat().st_size,"filename":p.name}
        self.specs.append([rid,str(p),hashlib.sha256(p.read_bytes()).hexdigest()])

    def run_cli(self,*flags,specs=None):
        self.index.write_text(json.dumps({"recordings":self.rows}))
        cmd=[sys.executable,str(SCRIPT),"--index",str(self.index),"--work-dir",str(self.root)]
        for spec in specs or self.specs:cmd+=["--segment",*spec]
        cp=subprocess.run(cmd+list(flags),capture_output=True,text=True,timeout=30)
        self.assertIn(cp.returncode,(0,2),(cp.stdout,cp.stderr))
        return json.loads(cp.stdout if cp.returncode==0 else cp.stderr)

    def test_join_verified_copies_and_never_overwrite_or_remove_them(self):
        checked=self.run_cli()
        self.assertEqual(checked.get("decision"),"eligible_for_offline_join",checked)
        self.assertEqual(checked["observed_boundary_gap_seconds"],2)
        out=self.root/"joined.mp4"
        self.assertEqual(self.run_cli("--output",str(out))["decision"],"blocked")
        self.assertFalse(out.exists())
        done=self.run_cli("--output",str(out),"--accept-boundary-gap")
        self.assertEqual(done.get("decision"),"validated_derivative",done)
        self.assertEqual(done["output_sha256"],hashlib.sha256(out.read_bytes()).hexdigest())
        self.assertEqual(self.run_cli("--output",str(out),"--accept-boundary-gap")["decision"],"blocked")
        for _,p,h in self.specs:self.assertEqual(hashlib.sha256(Path(p).read_bytes()).hexdigest(),h)

    def test_wrong_or_ambiguous_room_stale_hash_and_overlap_are_rejected(self):
        self.rows["b"]["stopping"]=True
        self.assertEqual(self.run_cli()["decision"],"blocked")
        self.rows["b"].pop("stopping")
        self.rows["b"]["viewer_samples"][0]["room_id"]="999"
        self.assertEqual(self.run_cli()["decision"],"blocked")
        self.rows["b"]["viewer_samples"].append({"room_id":"123","viewers":0,"seconds":1})
        self.assertEqual(self.run_cli()["decision"],"blocked")
        self.rows["b"]["viewer_samples"]=[{"room_id":"123","viewers":0,"seconds":0}]
        self.rows["b"]["media_started_at"]=1000.5
        self.assertEqual(self.run_cli()["decision"],"blocked")
        self.rows["b"]["media_started_at"]=1003
        self.specs[1][-1]="1"*64
        self.assertEqual(self.run_cli()["decision"],"blocked")
        self.assertEqual(sorted(p.name for p in self.root.glob("*.mp4")),["a.mp4","b.mp4"])

    def test_mismatched_geometry_or_unproven_path_refuses_publication(self):
        self.make("c",1003,750,sz="96x64")
        out=self.root/"mismatch.mp4"
        result=self.run_cli("--output",str(out),"--accept-boundary-gap",specs=[self.specs[0],self.specs[2]])
        self.assertEqual(result["decision"],"blocked")
        self.assertIn("layout",result["reason"])
        self.assertFalse(out.exists())
        src=self.root/"b.mp4"; actual=self.root/"backup.mp4"; src.rename(actual);src.symlink_to(actual)
        self.assertEqual(self.run_cli(specs=self.specs[:2])["decision"],"blocked")
        self.assertTrue(actual.is_file())
