package main

const pyLSScript = `import datetime, os, stat, sys
paths = sys.argv[1:] or ["."]
multi = len(paths) > 1
for idx, raw in enumerate(paths):
    p = os.path.expanduser(raw)
    if multi:
        if idx: print()
        print(f"=== {raw} ===")
    try:
        if os.path.isfile(p) or os.path.islink(p):
            st = os.lstat(p)
            ts = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            print(f"FILE  {st.st_size:>10}  {ts}  {os.path.basename(p)}")
            continue
        items = sorted(os.scandir(p), key=lambda e: e.name.lower())
    except OSError as e:
        print(f"ERROR: {raw}: {e}", file=sys.stderr)
        continue
    for ent in items:
        try:
            st = ent.stat(follow_symlinks=False)
            kind = "LINK" if stat.S_ISLNK(st.st_mode) else ("DIR " if stat.S_ISDIR(st.st_mode) else "FILE")
            ts = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
            sz = "-" if kind == "DIR " else str(st.st_size)
            print(f"{kind}  {sz:>10}  {ts}  {ent.name}")
        except OSError:
            print(f"????           ?  ----------------  {ent.name}")
`

const pyDFScript = `import os, shutil, sys
def fmt(n):
    for u in ("B","K","M","G","T"):
        if n < 1024 or u == "T": return f"{n:.1f}{u}" if u != "B" else f"{n}B"
        n /= 1024
targets = []
if sys.argv[1:]:
    targets = [(p, "-", os.path.expanduser(p)) for p in sys.argv[1:]]
elif os.name == "nt":
    for c in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        d = f"{c}:\\"
        if os.path.exists(d): targets.append((d, "ntfs", d))
elif os.path.exists("/proc/mounts"):
    skip = {"proc","sysfs","devtmpfs","devpts","tmpfs","cgroup","cgroup2","pstore","bpf","tracefs","debugfs","securityfs","hugetlbfs","mqueue","fusectl","configfs","efivarfs","autofs","nsfs","squashfs","overlay"}
    seen = set()
    for line in open("/proc/mounts", encoding="utf-8", errors="ignore"):
        parts = line.split()
        if len(parts) >= 3 and parts[2] not in skip and not parts[2].startswith("fuse.portal"):
            mp = parts[1].encode("utf-8").decode("unicode_escape")
            if mp not in seen:
                seen.add(mp)
                targets.append((parts[0], parts[2], mp))
print(f"{'SOURCE':<28} {'TYPE':<8} {'TOTAL':>8} {'USED':>8} {'AVAIL':>8} {'USE%':>5}  MOUNT")
for dev, fstype, mp in targets:
    try:
        u = shutil.disk_usage(mp)
        if u.total == 0: continue
        pct = int(round(u.used * 100.0 / u.total))
        print(f"{dev[:28]:<28} {fstype[:8]:<8} {fmt(u.total):>8} {fmt(u.used):>8} {fmt(u.free):>8} {pct:>4}%  {mp}")
    except OSError:
        pass
`

const pyDUScript = `import os, sys
def fmt(n):
    for u in ("B","K","M","G","T"):
        if n < 1024 or u == "T": return f"{n:.1f}{u}" if u != "B" else f"{n}B"
        n /= 1024
def tree_size(root):
    total = 0
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_symlink(): continue
                        if e.is_dir(follow_symlinks=False): stack.append(e.path)
                        else: total += e.stat(follow_symlinks=False).st_size
                    except OSError: pass
        except OSError: pass
    return total
for raw in (sys.argv[1:] or ["."]):
    p = os.path.expanduser(raw)
    rows = []
    try:
        for e in os.scandir(p):
            try:
                sz = tree_size(e.path) if e.is_dir(follow_symlinks=False) else e.stat(follow_symlinks=False).st_size
                rows.append((sz, e.name + ("/" if e.is_dir(follow_symlinks=False) else "")))
            except OSError: pass
    except OSError as err:
        print(f"ERROR: {raw}: {err}", file=sys.stderr)
        continue
    rows.sort(key=lambda x: x[0], reverse=True)
    tot = sum(r[0] for r in rows)
    print(f"TOTAL  {fmt(tot):>8}  {raw}")
    for sz, name in rows[:40]:
        print(f"       {fmt(sz):>8}  {name}")
`

const pyCatScript = `import os, sys
limit = 262144
multi = len(sys.argv[1:]) > 1
for idx, raw in enumerate(sys.argv[1:]):
    p = os.path.expanduser(raw)
    if multi:
        if idx: print()
        print(f"=== {raw} ===")
    try:
        with open(p, "rb") as f:
            data = f.read(limit + 1)
        sys.stdout.write(data[:limit].decode("utf-8", errors="replace"))
        if len(data) > limit:
            print(f"\n... [truncated at {limit} bytes]", file=sys.stderr)
    except OSError as e:
        print(f"ERROR: {raw}: {e}", file=sys.stderr)
        sys.exit(1)
`

func normalizeRemoteArgs(args []string) []string {
	out := make([]string, len(args))
	for i, a := range args {
		out[i] = normalizeRemotePath(a)
	}
	return out
}

func cmdLS(args []string) int {
	argv := append([]string{"python3", "-c", pyLSScript}, normalizeRemoteArgs(args)...)
	return streamRunSpec(taskSpec{Argv: argv, TimeoutSec: 60})
}

func cmdDF(args []string) int {
	argv := append([]string{"python3", "-c", pyDFScript}, normalizeRemoteArgs(args)...)
	return streamRunSpec(taskSpec{Argv: argv, TimeoutSec: 30})
}

func cmdDU(args []string) int {
	argv := append([]string{"python3", "-c", pyDUScript}, normalizeRemoteArgs(args)...)
	return streamRunSpec(taskSpec{Argv: argv, TimeoutSec: 120})
}

func cmdCat(args []string) int {
	if len(args) == 0 {
		return printRequestedHelp([]string{"cat"})
	}
	argv := append([]string{"python3", "-c", pyCatScript}, normalizeRemoteArgs(args)...)
	return streamRunSpec(taskSpec{Argv: argv, TimeoutSec: 60})
}
