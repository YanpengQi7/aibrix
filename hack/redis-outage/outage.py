"""Take Redis away from a running AIBrix and record what the GPU optimizer and the autoscaler do.

running: Redis is down for 10 minutes while the optimizer runs.
restart: Redis is down for 7 minutes and the optimizer restarts during that time.
"""

import collections
import json
import subprocess
import sys
import time

version, scenario = sys.argv[1:]
SYS = ["-n", "aibrix-system"]
OPTIMIZER = "deployment/aibrix-gpu-optimizer"
start = time.time()


def kubectl(*args, check=True, stdin=None):
    p = subprocess.run(["kubectl", *args], input=stdin, text=True, capture_output=True)
    if check and p.returncode:
        raise SystemExit(f"kubectl {' '.join(args)}: {p.stderr}")
    return p.stdout.strip()


def say(text):
    print(f"{time.time() - start:6.0f}s  {text}", flush=True)


def suggestion():
    out = kubectl("get", "--raw", "/api/v1/namespaces/aibrix-system/services/aibrix-gpu-optimizer:8080"
                  "/proxy/metrics/default/mock-llama2-7b", check=False)
    lines = [line for line in out.splitlines() if line.startswith("vllm:deployment_replicas")]
    return int(lines[0].split()[-1]) if lines else None


def deployment():
    d = json.loads(kubectl("get", "deployment", "mock-llama2-7b", "-o", "json"))
    return d["spec"]["replicas"], d["status"].get("readyReplicas", 0)


def cpu_seconds():
    out = kubectl(*SYS, "exec", OPTIMIZER, "--", "cat", "/sys/fs/cgroup/cpu.stat", check=False)
    return int(out.split()[1]) / 1e6 if out.startswith("usage_usec") else None


def watch(seconds, until=None):
    """Print each change. Return the lowest suggestion and replica count, and the client's status codes."""
    end, last, low, codes = time.time() + seconds, None, {}, collections.Counter()
    begin = time.time()
    while time.time() < end:
        s, (spec, ready) = suggestion(), deployment()
        if s is not None:
            low["suggestion"] = min(s, low.get("suggestion", s))
        low["replicas"] = min(spec, low.get("replicas", spec))
        if (s, spec, ready) != last:
            say(f"suggested {s}, deployment {spec}, ready {ready}")
            last = (s, spec, ready)
        if until and until(s, spec, ready):
            break
        time.sleep(3)
    for line in kubectl("logs", "client", f"--since={int(time.time() - begin) + 1}s").splitlines():
        codes.update(json.loads(line))
    return low, dict(codes)


def redis(up):
    kubectl(*SYS, "scale", "deployment/aibrix-redis-master", f"--replicas={int(up)}")
    if up:
        kubectl(*SYS, "rollout", "status", "deployment/aibrix-redis-master", "--timeout=120s")
    else:
        kubectl(*SYS, "wait", "--for=delete", "pod", "-l", "app=redis,role=master", "--timeout=120s")


image = kubectl(*SYS, "get", OPTIMIZER, "-o", "jsonpath={.spec.template.spec.containers[0].image}")
patched = kubectl(*SYS, "exec", OPTIMIZER, "--", "python", "-c",
                  "import aibrix.gpu_optimizer.load_monitor.load_reader as r; print(hasattr(r, 'LoadReadError'))")
say(f"{version} / {scenario}: image {image}, has LoadReadError: {patched}")
if patched != str(version == "pr"):
    raise SystemExit("wrong code in the image")

# One replica serves 2 requests per second, so 5 requests per second need 3 (a suggestion of about 250).
profile = {"gpu": "mock-llama2-7b", "cost": 1.0, "tputs": [[2.0] * 5] * 8, "created": time.time(),
           "indexes": [[4, 8, 16, 32, 64, 128, 256, 512], [128, 256, 512, 1024, 2048]]}
kubectl(*SYS, "exec", "-i", "deployment/aibrix-redis-master", "--", "redis-cli", "-x", "SET",
        "aibrix:profile_llama2-7b_mock-llama2-7b", stdin=json.dumps(profile))
kubectl("apply", "-f", __file__.replace("outage.py", "client.yaml"))
kubectl("wait", "--for=condition=Ready", "pod/client", "--timeout=120s")

say("traffic starts: 5 requests per second")
# Without traffic the optimizer suggests 0, so the autoscaler starts after the traffic is known.
watch(180, until=lambda s, spec, ready: s and 200 < s <= 290)
kubectl("apply", "-f", __file__.replace("outage.py", "autoscaler.yaml"))
say("the autoscaler starts")
watch(270)
low, codes = watch(30)
say(f"before the outage: lowest {low}, client {codes}")
if not 200 < low["suggestion"] <= 300 or low["replicas"] != 3 or not codes.get("200"):
    raise SystemExit("not steady at 3 replicas before the outage, the test says nothing")

redis(up=False)
say("Redis is down")
if scenario == "restart":
    kubectl(*SYS, "rollout", "restart", OPTIMIZER)
    kubectl(*SYS, "rollout", "status", OPTIMIZER, "--timeout=120s")
    say("the optimizer restarted")
cpu, t = cpu_seconds(), time.time()
outage, codes = watch(600 if scenario == "running" else 420)
used = cpu_seconds()
failed = kubectl(*SYS, "logs", OPTIMIZER, "--since=30s").count("Failed to read from Redis")
say(f"during the outage: lowest {outage}, client {codes}")
if cpu is not None and used is not None:
    say(f"optimizer CPU: {100 * (used - cpu) / (time.time() - t):.0f}% of a core")
say(f"failed reads in the log of the last 30 s: {failed}")

redis(up=True)
say("Redis is back")
after, codes = watch(300)
say(f"after the outage: lowest {after}, client {codes}")
say(f"end: suggested {suggestion()}, deployment {deployment()}")
restarts = kubectl(*SYS, "get", "pods", "-l", "app=gpu-optimizer", "-o",
                   "jsonpath={.items[*].status.containerStatuses[0].restartCount}")
say(f"optimizer container restarts: {restarts}")
if version == "pr" and min(outage["suggestion"], outage["replicas"], after["suggestion"], after["replicas"]) < 1:
    raise SystemExit("FAIL: dropped to 0")
