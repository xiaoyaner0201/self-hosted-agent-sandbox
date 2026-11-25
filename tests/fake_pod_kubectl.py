#!/usr/bin/env python3
"""Fake kubectl for the pod driver's offline checks: Pods are JSON records, ``exec`` runs locally.

State file FAKE_KUBECTL_STATE: {"pods": {name: pod}, "quota_full": n, "ready_fail": bool, "resize_fail": bool}.
Every call is appended to <state>.log as JSON. Never contacts a cluster.
"""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

state_path = Path(os.environ["FAKE_KUBECTL_STATE"])
a = sys.argv[1:]
ns = a[a.index("-n") + 1] if "-n" in a else ""
a = a[a.index("-n") + 2:] if "-n" in a else a
body = sys.stdin.read() if a and a[0] in ("create", "delete") and "-f" in a else ""
st = json.loads(state_path.read_text()) if state_path.exists() else {"pods": {}}
with Path(str(state_path) + ".log").open("a") as log:
    log.write(json.dumps({"args": a, "namespace": ns, "body": body,
                          "env_ws": os.environ.get("KUBECTL_REMOTE_COMMAND_WEBSOCKETS")}) + "\n")


def save():
    state_path.write_text(json.dumps(st))


def die(msg, rc=1):
    print(msg, file=sys.stderr)
    sys.exit(rc)


cmd = a[0]
if cmd == "create":
    if st.get("quota_full", 0) > 0:
        st["quota_full"] -= 1
        save()
        die('Error from server (Forbidden): pods "x" is forbidden: exceeded quota: sbx-quota')
    pod = json.loads(body)
    name = pod["metadata"]["name"]
    if name in st["pods"]:
        die(f'pods "{name}" already exists')
    pod["metadata"].update(uid=str(uuid.uuid4()), creationTimestamp="2026-01-01T00:00:00Z")
    pod["status"] = {"conditions": [{"type": "Ready", "status": "True", "lastTransitionTime": "2026-01-01T00:00:01Z"}],
                     "containerStatuses": [{"imageID": "sha256:abc", "state": {"running": {"startedAt": "x"}}}]}
    st["pods"][name] = pod
    save()
    print(f"pod/{name} created")
elif cmd == "wait":
    if st.get("ready_fail"):
        die("timed out waiting for the condition")
    name = a[2].split("/", 1)[1]
    sys.exit(0 if name in st["pods"] else 1)
elif cmd == "get":
    name = a[2]
    pod = st["pods"].get(name)
    if pod is None:
        if "--ignore-not-found" in a:
            sys.exit(0)
        die(f'pods "{name}" not found')
    print(json.dumps(pod))
elif cmd == "delete":
    if "-l" in a:
        sel = a[a.index("-l") + 1]
        k, v = sel.split("=", 1)
        gone = [n for n, p in st["pods"].items() if p["metadata"]["labels"].get(k) == v]
        for n in gone:
            del st["pods"][n]
        save()
        print("\n".join(f"pod/{n}" for n in gone))
    elif any(x.startswith("--raw=") for x in a):
        path = next(x for x in a if x.startswith("--raw="))[6:]
        name = path.rsplit("/", 1)[1]
        opts = json.loads(body)
        pod = st["pods"].get(name)
        if pod is None:
            die("NotFound")
        if opts.get("preconditions", {}).get("uid") != pod["metadata"]["uid"]:
            die("Conflict: Precondition failed: UID in precondition")
        del st["pods"][name]
        save()
    else:
        st["pods"].pop(a[2], None)
        save()
elif cmd == "patch":
    if st.get("resize_fail"):
        die("the server could not find the requested resource")
    name = a[2]
    patch = json.loads(a[a.index("-p") + 1])
    c = st["pods"][name]["spec"]["containers"][0]
    for part, vals in patch["spec"]["containers"][0]["resources"].items():
        c.setdefault("resources", {}).setdefault(part, {}).update(vals)
    st.setdefault("patches", []).append({"sub": a[a.index("--subresource") + 1], "patch": patch})
    save()
elif cmd == "exec":
    argv = a[a.index("--") + 1:]
    sys.exit(subprocess.run(argv, stdin=sys.stdin if "-i" in a else subprocess.DEVNULL).returncode)
else:
    die(f"unexpected {a}")
