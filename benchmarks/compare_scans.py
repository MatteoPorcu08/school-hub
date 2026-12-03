"""Reproducible comparison of strict previous scan and advisory incremental cache."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from performance import StatusCache, run_native

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--files",type=int,default=1200)
    parser.add_argument("--bytes",type=int,default=65536)
    parser.add_argument("--runs",type=int,default=3)
    parser.add_argument("--output",default="benchmark.json")
    args=parser.parse_args()
    binary=Path(__file__).resolve().parents[1]/"target"/"release"/("schoolhub-scan.exe" if os.name=="nt" else "schoolhub-scan")
    def measure(fn):
        t=time.perf_counter(); result=fn(); return result,round(time.perf_counter()-t,6)
    with tempfile.TemporaryDirectory(prefix="schoolhub-benchmark-") as d:
        base=Path(d); root=base/"docs"; root.mkdir()
        for i in range(args.files):
            folder=root/str(i//100); folder.mkdir(exist_ok=True)
            data=hashlib.sha256(str(i).encode()).digest()
            (folder/f"{i}.bin").write_bytes((data*((args.bytes+31)//32))[:args.bytes])
        def full(root):
            return run_native(binary,["scan",root,min(4,max(1,(os.cpu_count() or 2)//2))])
        cache=StatusCache(base/"cache.sqlite",binary,min_bytes=0)
        adaptive=StatusCache(base/"adaptive.sqlite",binary)
        expected,old_first=measure(lambda:full(root))
        actual,cold=measure(lambda:cache.scan(root,full))
        assert actual==expected
        actual,adaptive_cold=measure(lambda:adaptive.scan(root,full))
        assert actual==expected
        full_times=[]; warm_times=[]; adaptive_times=[]
        for _ in range(args.runs):
            expected,t=measure(lambda:full(root)); full_times.append(t)
            actual,t=measure(lambda:cache.scan(root,full)); warm_times.append(t)
            assert actual==expected
            actual,t=measure(lambda:adaptive.scan(root,full)); adaptive_times.append(t)
            assert actual==expected
        changed=sorted(root.rglob("*.bin"))[:3]
        for p in changed: p.write_bytes(b"changed")
        actual,delta=measure(lambda:cache.scan(root,full))
        expected,full_delta=measure(lambda:full(root))
        assert actual==expected
        actual,adaptive_delta=measure(lambda:adaptive.scan(root,full))
        assert actual==expected
        result={"os":sys.platform,"files":args.files,"bytes_per_file":args.bytes,
                "changed_files":len(changed),"strict_first_s":old_first,
                "strict_median_s":statistics.median(full_times),"cache_cold_s":cold,
                "cache_warm_median_s":statistics.median(warm_times),
                "cache_after_3_changes_s":delta,"strict_after_3_changes_s":full_delta,
                "adaptive_cold_s":adaptive_cold,"adaptive_median_s":statistics.median(adaptive_times),
                "adaptive_after_3_changes_s":adaptive_delta,
                "scope":"advisory local hash/status only; not GitHub network or total sync",
                "all_manifests_equal":True}
        Path(args.output).write_text(json.dumps(result,indent=2),encoding="utf-8")
        print(json.dumps(result,indent=2))
if __name__=="__main__":
    main()
