#!/usr/bin/env python3
"""Runs the build-cache workload on each backend and prints the comparison table and, if the candidate (kstash) is
among the backends, the gate's verdict (README.md: what each row is, the win rule).

usage: gate.py [--runs 2] [--reps 15] [--colds 5] [--edits 20] [--fillx 4.7] [--mib 256] [BACKEND...]
               (default: sqlite sqlite16k lmdb mdbx)
The whole matrix runs `--runs` times, the backends in reverse order every other run. Every build is a fresh
`bench build` process. Stores live in /var/tmp/kstash-bench.* and are deleted after each step (and on failure or
Ctrl-C); raw rows go to bench/results/<time>-<pid>.jsonl. Runs under nice 10, at most 12 store processes at once.
Exits non-zero on a failed verdict or if any build or fill process failed or crashed."""
import argparse, json, os, shutil, signal, statistics, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
BENCH = os.path.join(HERE, "build", "bench")
FILLERS = 4  # parallel fill processes
BODIES = 5000

ap = argparse.ArgumentParser()
ap.add_argument("--mib", type=int, default=256, help="store budget")
ap.add_argument("--runs", type=int, default=2, help="times the whole matrix runs, alternating the backend order")
ap.add_argument("--reps", type=int, default=15, help="all-hit builds per lookup measurement")
ap.add_argument("--colds", type=int, default=5, help="fresh stores for K = 1 (one cold build each)")
ap.add_argument("--edits", type=int, default=20, help="edit builds per worktree after its cold build")
ap.add_argument("--fillx", type=float, default=4.7, help="the fill writes this many budgets")
ap.add_argument("--candidate", help="the backend the verdict judges (default: kstash if included)")
ap.add_argument("backends", nargs="*", default=["sqlite", "sqlite16k", "lmdb", "mdbx"])

# Each backend in its best known configuration for this workload (README.md "Backends").
CONFIG = {
    "kstash": ["backend=kstash"],
    "sqlite": ["backend=sqlite", "busyus=200", "nockpt=1", "walcap=1024"],
    "sqlite16k": ["backend=sqlite", "page=16384", "busyus=200", "nockpt=1", "walcap=1024"],
    "lmdb": ["backend=lmdb", "rdahead=1"],
    "mdbx": ["backend=mdbx", "rdahead=1"],
}
LOG_LOCK = threading.Lock()
# Mean value size (bench.zig valueSize: an even draw from the code-size table) + 40 B, as the LRU backends count.
with open(os.path.join(HERE, "code-sizes.txt")) as sizes:
    SIZES = [min(16384, max(200, int(line) * 13 // 10 + 100)) for line in sizes if line.strip()]
ENTRY = sum(SIZES) / len(SIZES) + 40

STORES = set()
FAILURES = []  # every failed or crashed process, from any thread
FAIL_LOCK = threading.Lock()
RUN = 0


def log(kind, be, **kw):
    with LOG_LOCK:
        LOG.write(json.dumps({**kw, "kind": kind, "backend": be, "run": RUN}) + "\n")
        LOG.flush()


def store():
    d = tempfile.mkdtemp(prefix="kstash-bench.", dir="/var/tmp")
    STORES.add(d)
    return d


def drop(d):
    shutil.rmtree(d)
    STORES.discard(d)


def failed(res, what, rc, err):
    why = f"killed by {signal.Signals(-rc).name}" if rc < 0 else f"exit {rc}"
    record(res, f"{what}: {why}: {err.strip()[-300:]}")


def record(res, msg):
    print(f"  FAILED {msg}", file=sys.stderr, flush=True)
    with FAIL_LOCK:
        FAILURES.append(msg)
        res["failed"] += 1


def build(be, d, res, wt=0, b=0, trace=None):
    """One build process; its row, or None if it failed (recorded in `res` and FAILURES)."""
    cmd = [BENCH, "build", f"dir={d}", f"mib={args.mib}", f"wt={wt}", f"build={b}"] + CONFIG[be]
    if trace:
        cmd = ["strace", "-f", "-c", "-o", trace] + cmd
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if r.returncode != 0:
        failed(res, f"{be} build wt={wt} build={b}", r.returncode, r.stderr)
        return None
    if r.stderr.strip():
        print(f"  {be} stderr: {r.stderr.strip()[:300]}", file=sys.stderr)
    row = json.loads(r.stdout)
    log("trace" if trace else "build", be, dir=d, **row)
    with FAIL_LOCK:
        res["wrong"] += row["wrong"]
        res["errors"] += row["errors"]
    return row


def fill(be, d, total, scatter, res):
    """FILLERS processes put `total` entries; returns the per-window rows."""
    each = total // FILLERS
    extra = [f"scatter={FILLERS}"] if scatter else []
    ps, rows = [], []
    try:
        for w in range(FILLERS):
            cmd = [BENCH, "fill", f"dir={d}", f"mib={args.mib}", f"wt={w}", f"count={each}"] + CONFIG[be] + extra
            ps.append(subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace"))
        for w, p in enumerate(ps):
            out, err = p.communicate()
            if p.returncode != 0:
                failed(res, f"{be} fill wt={w}", p.returncode, err)
                continue
            mine = [json.loads(l) for l in out.splitlines()]
            if not mine or mine[-1]["done"] != each:
                record(res, f"{be} fill wt={w}: incomplete output")
                continue
            res["errors"] += mine[-1]["errors"]  # cumulative per filler
            rows += mine
    finally:  # don't let fillers outlive their store on interrupt
        for p in ps:
            if p.poll() is None:
                p.kill()
                p.wait()
    for r in rows:
        log("fill", be, **r)
    return rows


def du(d):
    app = int(subprocess.check_output(["du", "-s", "-B1", "--apparent-size", d]).split()[0])
    alloc = int(subprocess.check_output(["du", "-s", "-B1", d]).split()[0])
    return app / 2**20, alloc / 2**20


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def ms(us):
    return f"{us / 1000:.2f}" if us < 10_000 else f"{us / 1000:.1f}"


# A cell: (text, the median the win rule compares, or None).
NONE = ("?", None)


def med_p95(xs):
    return (f"{ms(statistics.median(xs))} / {ms(pct(xs, 95))}", statistics.median(xs)) if xs else NONE


def med_min(xs):
    return (f"{ms(statistics.median(xs))} ({ms(min(xs))})", statistics.median(xs)) if xs else NONE


def lookups(be, d, res, name):
    rows = [r for r in (build(be, d, res) for _ in range(args.reps)) if r]
    res[f"lookup {name}"] = med_min([r["lookup_us"] for r in rows])
    res[f"open {name}"] = med_min([r["open_us"] for r in rows])
    res[f"misses {name}"] = sum(r["misses"] for r in rows)


def worktrees(be, d, k, res):
    """K worktrees at once on store `d`, each a cold build then `edits` edit builds, one process each."""
    rows, lock = [], threading.Lock()
    gate = threading.Barrier(k)
    stop = threading.Event()

    def worktree(wt):
        try:
            gate.wait()
            for b in range(args.edits + 1):
                if stop.is_set():
                    break
                r = build(be, d, res, wt, b)
                if r:
                    with lock:
                        rows.append(r)
        except Exception as e:  # a thread's exception would only be printed: count it
            record(res, f"{be} worktree {wt}: {e!r}")

    ts = [threading.Thread(target=worktree, args=(w,)) for w in range(k)]
    try:
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    finally:
        stop.set()
        gate.abort()
        for t in ts:
            if t.is_alive():
                t.join()
    return rows


def written_cost(w):
    if not w:
        return NONE, None
    median, mean = statistics.median(w), statistics.mean(w)
    label = f"{median / 1024:.1f} / {mean / 1024:.1f} / {max(w) / 1024:.1f}"
    return (label, median), mean  # median vs SQLite; mean vs the absolute limit


def run_backend(be):
    res = {"wrong": 0, "errors": 0, "failed": 0}

    # Lookups on a 5k-entry store.
    d = store()
    build(be, d, res)
    lookups(be, d, res, "small")
    drop(d)

    # Write path: K worktrees on one store; K = 1 on `colds` fresh stores (one cold build each).
    for k in (1, 4, 12):
        rows = []
        trace_written = None
        stores = args.colds if k == 1 else 1
        for i in range(stores):
            d = store()
            rows += worktrees(be, d, k, res)
            if k == 1 and i == stores - 1 and shutil.which("strace"):
                out = os.path.join(d, "strace.txt")
                traced = build(be, d, res, b=args.edits + 1, trace=out)
                if traced:
                    with open(out) as counts:
                        total = [line.split() for line in counts if line.rstrip().endswith("total")]
                    res["syscalls"] = (total[0][3], int(total[0][3])) if total else NONE
                    trace_written = traced["wchar"]
            drop(d)
        cold = [r for r in rows if r["build"] == 0]
        edit = [r for r in rows if r["build"] > 0]
        res[f"cold publish K={k}"] = med_p95([r["publish_us"] for r in cold])
        res[f"edit lookup K={k}"] = med_p95([r["lookup_us"] for r in edit])
        res[f"edit publish K={k}"] = med_p95([r["publish_us"] for r in edit])
        res[f"edit total K={k}"] = med_p95([r["open_us"] + r["lookup_us"] + r["publish_us"] + r["close_us"] for r in edit])
        w = [r["wchar"] for r in edit]
        if trace_written is not None:
            w.append(trace_written)  # another K=1 edit; only its timings are distorted
        res[f"edit written K={k}"], res[f"edit written mean K={k}"] = written_cost(w)
        res[f"busy K={k}"] = (f"{sum(r['busy'] for r in rows)} / {sum(r['busy_us'] for r in rows) / 1000:.0f}", None)

    # Lookups on a full store, the build's entries scattered among the fill (0.8 budget in all: no eviction yet).
    d = store()
    fill(be, d, int(0.8 * args.mib * 2**20 / ENTRY) - BODIES, scatter=True, res=res)
    lookups(be, d, res, "full scattered")
    drop(d)

    # Fill to `fillx` budgets: cost per entry as the store fills and evicts, disk at the budget; then lookups of
    # one build's entries published together on that full store.
    d = store()
    total = int(args.fillx * args.mib * 2**20 / ENTRY)
    rows = fill(be, d, total, scatter=False, res=res)
    per_filler = total // FILLERS
    first = [r["row_us"] for r in rows if r["done"] <= per_filler / args.fillx]
    last = [r["row_us"] for r in rows if r["done"] > per_filler * (1 - 1 / args.fillx)]
    res["fill first budget"] = (f"{statistics.median(first):.1f}", statistics.median(first)) if first else NONE
    res["fill last budget"] = (f"{statistics.median(last):.1f}", statistics.median(last)) if last else NONE
    res["fill batch max"] = (f"{max(r['batch_max_us'] for r in rows) / 1000:.1f}", max(r["batch_max_us"] for r in rows)) if rows else NONE
    app, alloc = du(d)
    res["disk apparent"] = (f"{app:.0f}", app)
    res["disk"] = (f"{alloc:.0f}", alloc)
    build(be, d, res)
    lookups(be, d, res, "full together")
    drop(d)
    res["misses"] = (f"{res['misses small']} / {res['misses full scattered']} / {res['misses full together']}", None)
    for key in ("wrong", "errors", "failed"):
        res[key] = (str(res[key]), None)
    return res


# label, key, the baselines the candidate's median must be below in every run (README.md "Win rule").
SQL = ("sqlite", "sqlite16k")
LOOK = ("sqlite", "sqlite16k", "lmdb")
ROWS = [
    ("lookups, 5k-entry store (ms, fresh process, median (min))", "lookup small", LOOK),
    ("lookups, full store, scattered", "lookup full scattered", LOOK),
    ("lookups, full store, published together", "lookup full together", LOOK),
    ("open, 5k-entry store (ms, median (min))", "open small", SQL),
    ("open, full store, scattered", "open full scattered", SQL),
    ("open, full store, published together", "open full together", SQL),
    ("misses in all-hit builds (small / scattered / together)", "misses", ()),
    ("cold publish K = 1 (ms, median / p95)", "cold publish K=1", SQL),
    ("cold publish K = 4", "cold publish K=4", SQL),
    ("cold publish K = 12", "cold publish K=12", SQL),
    ("edit lookups K = 1", "edit lookup K=1", LOOK),
    ("edit lookups K = 4", "edit lookup K=4", LOOK),
    ("edit lookups K = 12", "edit lookup K=12", LOOK),
    ("edit publish K = 1", "edit publish K=1", SQL),
    ("edit publish K = 4", "edit publish K=4", SQL),
    ("edit publish K = 12", "edit publish K=12", SQL),
    ("edit build, store total K = 1 (open+lookups+publish+close)", "edit total K=1", SQL),
    ("edit build, store total K = 4", "edit total K=4", SQL),
    ("edit build, store total K = 12", "edit total K=12", SQL),
    ("written per edit build K = 1 (KiB, median / mean / max)", "edit written K=1", SQL),
    ("written per edit build K = 4", "edit written K=4", SQL),
    ("written per edit build K = 12", "edit written K=12", SQL),
    ("lock waits K = 12 (count / ms, all builds)", "busy K=12", ()),
    ("syscalls per edit build (whole process)", "syscalls", SQL),
    ("disk after the fill (MiB, apparent)", "disk apparent", SQL),
    ("disk after the fill (MiB, allocated)", "disk", SQL),
    ("publish per entry, first budget of the fill (µs)", "fill first budget", SQL),
    ("publish per entry, last budget of the fill (µs)", "fill last budget", SQL),
    ("longest fill batch (ms)", "fill batch max", SQL),
    ("wrong reads", "wrong", ()),
    ("errors", "errors", ()),
    ("crashed or failed processes", "failed", ()),
]


def verdict(runs, c, mib):
    """Every compared quantity is a cost. A tie, absent sample or invalid run cannot win."""
    bad = []
    if len(runs) < 2:
        bad.append("need at least two runs in opposite orders")
    for i, run in enumerate(runs, 1):
        missing = {c, *LOOK} - run.keys()
        if missing:
            bad.append(f"run {i}: missing {', '.join(sorted(missing))}")
            continue
        for be, result in run.items():
            for key in ("misses small", "misses full scattered", "misses full together", "wrong", "errors", "failed"):
                v = result.get(key, "?")
                if isinstance(v, tuple):
                    v = v[0]
                if str(v) != "0":
                    bad.append(f"run {i}: {be} {key} = {v}")
        r = run[c]
        for label, key, versus in ROWS:
            for be in versus:
                if be == c:
                    continue
                mine, x = r.get(key, NONE)
                theirs, y = run[be].get(key, NONE)
                if x is None or y is None or not x < y:
                    bad.append(f"{label}: run {i}: {c} {mine} vs {be} {theirs}")
        for key in ("disk apparent", "disk"):
            size = r.get(key, NONE)[1]
            if size is None or not size <= 1.1 * mib:
                bad.append(f"run {i}: {key} {size} MiB: need ≤ 1.1 × budget")
        for k in (1, 4, 12):
            key = f"edit written mean K={k}"
            written = r.get(key)
            if written is None or not written <= 4096:
                bad.append(f"run {i}: {key} {written} B: need ≤ 4 KiB")
    return bad


def main():
    global RUN
    with open("/proc/cpuinfo") as info:
        cpu = next((line.split(":", 1)[1].strip() for line in info if line.startswith("model name")), "?")
    fs = subprocess.run(["findmnt", "-n", "-o", "FSTYPE", "-T", "/var/tmp"], capture_output=True, text=True).stdout.strip()
    print(f"{time.strftime('%Y-%m-%d %H:%M')}, {cpu}, {os.cpu_count()} CPUs, /var/tmp on {fs}, budget {args.mib} MiB, "
          f"{args.runs} runs, {args.reps} lookup reps, {args.colds} K=1 stores, {args.edits} edit builds per worktree, "
          f"fill {args.fillx} budgets; load before {os.getloadavg()[0]:.1f}", flush=True)
    t_all = time.time()
    runs = []
    for RUN in range(args.runs):
        order = args.backends if RUN % 2 == 0 else args.backends[::-1]
        results = {}
        for be in order:
            t0 = time.time()
            results[be] = run_backend(be)
            print(f"  run {RUN + 1} {be}: {time.time() - t0:.0f} s, load {os.getloadavg()[0]:.1f}", file=sys.stderr, flush=True)
            log("summary", be, **{k: v[0] if isinstance(v, tuple) else v for k, v in results[be].items()})
        runs.append(results)
    print(f"\n{time.time() - t_all:.0f} s; cells: run 1 · run 2 · …, run 2 in reverse backend order\n")
    print("| | " + " | ".join(args.backends) + " |")
    print("|---|" + "---|" * len(args.backends))
    for label, key, _ in ROWS:
        cells = [" · ".join(run[be].get(key, NONE)[0] for run in runs) for be in args.backends]
        print(f"| {label} | " + " | ".join(cells) + " |")
    bad = []
    if args.candidate in args.backends:
        bad = verdict(runs, args.candidate, args.mib)
        print(f"\ngate ({args.candidate}): " + ("pass" if not bad else f"FAIL, {len(bad)}:"))
        for b in bad:
            print(f"  {b}")
    if FAILURES:
        print(f"\n{len(FAILURES)} processes failed or crashed:", file=sys.stderr)
        for f in FAILURES:
            print(f"  {f}", file=sys.stderr)
    sys.exit(1 if FAILURES or bad else 0)


if __name__ == "__main__":
    args = ap.parse_args()
    for be in args.backends:
        if be not in CONFIG:
            ap.error(f"unknown backend {be}: {' | '.join(CONFIG)}")
    if len(set(args.backends)) != len(args.backends):
        ap.error("duplicate backend")
    if args.candidate is not None and args.candidate not in args.backends:
        ap.error("include the candidate in the backend list")
    args.candidate = args.candidate or "kstash"
    if min(args.runs, args.reps, args.colds, args.edits, args.mib) < 1 or not args.fillx >= 1:
        ap.error("counts and fill multiplier must be at least 1")
    if not os.path.exists(BENCH):
        sys.exit("no build/bench: run bench/build.sh")
    for be in SQL:
        CONFIG[be].append(f"mmap={4 * args.mib << 20}")
    os.nice(max(0, 10 - os.nice(0)))
    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with open(os.path.join(HERE, "results", time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}.jsonl"), "w") as LOG:
        try:
            main()
        finally:
            for d in list(STORES):
                drop(d)
