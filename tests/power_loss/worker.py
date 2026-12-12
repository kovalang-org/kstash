"""Unprivileged side of the power-loss suite. Each stage is a fresh process."""
from pathlib import Path
import subprocess
import sys

# B = 1 MiB, S = 64 KiB. Stop short of the first roll in each epoch,
# then drive the store through at least one manifest switch.
STAGES = dict(create=range(32), fill=range(32, 2560), repair=range(2560, 2816),
              wipe=range(2816, 2848), roll=range(2848, 3360))
KEYS = STAGES['roll'].stop


def main(tmp, stage):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import real_os as suite

    suite.DRV = f'{tmp}/bin/driver'
    if stage == 'build':
        subprocess.run(['tools/kova', 'build', '--release'], check=True, cwd=suite.ROOT)
        suite.build_driver(suite.DRV)
        return 0

    store = f'{tmp}/mnt/store'
    t = suite.Tally()
    if stage == 'verify':
        # No minimum number of survivors, even zero is legal. Scan again after
        # recovery: repair can make previously invisible records readable.
        how, _ = suite.run(t, store, 1, 'scan', 0, KEYS)
        survivors = t.c['hits']
        if how == 'ok' and suite.recovers(t, store, 1, 1 << 20, 'power loss'):
            suite.run(t, store, 1, 'scan', 0, KEYS)
        print(f'survivors={survivors} {t.c}')
    else:
        v1 = Path(store) / 'v1'
        if stage == 'repair':
            (v1 / f'index.{suite.manifest(store)["index_id"]}').unlink()
        if stage == 'wipe':
            (v1 / 'manifest').write_bytes(bytes(64))
        keys = STAGES[stage]
        # Driver control mode includes the optional sync on seal.
        how, st = suite.run(t, store, 1, 'put', keys.start, len(keys), kill_at=0 if stage == 'repair' else None)
        if how == 'ok':
            print(stage, st)
            t.require(st['written'] and not st['busy'], 'no puts')
            if stage in ('create', 'wipe'):
                t.require(st['wipes'] == 1 and not st['rolls'], 'expected a fresh epoch before its first roll')
            else:
                t.require(st['rolls'], 'no roll')
            if stage == 'fill':
                t.require(st['evicted'] and st['rebuilds'], 'no eviction or occupancy rebuild')
            if stage == 'repair':
                t.require(st['rebuilds'], 'no rebuild from segments')
    for note in t.notes:
        print(note)
    return 2 if t.c['wrong'] else int(bool(t.c['crashes'] or t.c['failures']))


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:]))
