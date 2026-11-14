"""Real multi-process test of the claim protocol against the real store."""
import os, sys, json, time, tempfile, multiprocessing as mp

STORE_DIR = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp()
os.environ["DHAN_TOKEN_STORE_PATH"] = os.path.join(STORE_DIR, "token.json")
sys.path.insert(0, "/sessions/amazing-brave-mayer/mnt/Server_kite-terminal /backend")

MINTLOG = os.path.join(STORE_DIR, "mints.log")


def claim(worker_id, barrier=None):
    """Faithful reproduction of the protocol both terminals now run."""
    import dhan_token_store as store
    if barrier is not None:
        barrier.wait()                      # maximise the race
    # 1. adopt without the lock
    rec = store.newer_than("")
    if rec:
        return f"{worker_id}:adopted"
    # 2. lock
    with store.lock() as held:
        # 3. RE-READ under the lock  <- the fix
        rec = store.newer_than("")
        if rec:
            return f"{worker_id}:adopted_under_lock"
        # 4. cooldown
        rec_now = store.read()
        if rec_now and store.cooldown_active(rec_now):
            return f"{worker_id}:cooldown"
        # 5. mint
        token = f"token-from-{worker_id}-{time.time()}"
        with open(MINTLOG, "a") as fh:
            fh.write(f"{worker_id}\n")
        store.publish(token, "1000000001", "2026-08-01T07:45:00", f"w{worker_id}")
        return f"{worker_id}:MINTED"


def claim_no_recheck(worker_id, barrier=None):
    """The OLD behaviour: lock but never re-read. Proves the test can detect a war."""
    import dhan_token_store as store
    if barrier is not None:
        barrier.wait()
    with store.lock() as held:
        token = f"token-from-{worker_id}"
        with open(MINTLOG, "a") as fh:
            fh.write(f"{worker_id}\n")
        store.publish(token, "1000000001", "", f"w{worker_id}")
        return f"{worker_id}:MINTED"


def _run(fn_name, n):
    if os.path.exists(MINTLOG):
        os.unlink(MINTLOG)
    p = os.environ["DHAN_TOKEN_STORE_PATH"]
    for f in (p, p + ".lock"):
        if os.path.exists(f):
            os.unlink(f)
    fn = globals()[fn_name]
    barrier = mp.Barrier(n)
    q = mp.Queue()

    def _worker(i):
        q.put(fn(i, barrier))

    procs = [mp.Process(target=_worker, args=(i,)) for i in range(n)]
    for pr in procs:
        pr.start()
    for pr in procs:
        pr.join(30)
    results = [q.get() for _ in range(n)]
    mints = sum(1 for r in results if "MINTED" in r)
    return mints, sorted(results)


if __name__ == "__main__":
    mp.set_start_method("fork", force=True)
    ok = True

    n = 8
    mints, res = _run("claim", n)
    print(f"  {n} processes racing with the claim protocol -> {mints} mint(s)")
    print(f"    {res}")
    if mints != 1:
        print("  FAIL: expected exactly 1 mint"); ok = False
    else:
        print("  ok   exactly one mint; the rest adopted")

    mints2, _ = _run("claim_no_recheck", n)
    print(f"  {n} processes WITHOUT the re-read -> {mints2} mint(s)")
    if mints2 <= 1:
        print("  FAIL: control case should show many mints (test is not sensitive)"); ok = False
    else:
        print(f"  ok   control shows {mints2} mints — the re-read is what prevents the war")

    sys.exit(0 if ok else 1)
