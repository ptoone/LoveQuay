"""Push the hand-kept citizen log into the verification KV namespace.

    python tools/sync_citizens.py --new             # mint a number into the log
    python tools/sync_citizens.py --new 5           # or five
    python tools/sync_citizens.py                   # show what would change
    python tools/sync_citizens.py --apply           # write it
    python tools/sync_citizens.py --apply --prune   # and delete what the log dropped
    python tools/sync_citizens.py --check LQ-1234-5678

Issuing a card is two steps: mint the number, then sync. --new appends a row
with today's date and status active, and you fill in the holder and the renewal
date by hand. Do not invent numbers — the last character is a checksum over the
other seven, so a number you made up will almost certainly be rejected, and
that rejection is the only thing standing between a typo and a card that can
never be verified.

The log is a CSV you edit by hand. It lives at tools/local/citizens.csv, which
is gitignored, and this script refuses to read a log that git does not ignore.

That refusal is the whole security design, so it is worth saying why. The site
is served by GitHub Pages from the branch, with a .nojekyll file, which means
every committed file is a public URL — tools/build_brand.py is readable right
now at lovequay.com/tools/build_brand.py, and so would a list of card numbers
be. A card number is checkable by anyone, which is fine and intended; a *list*
of the valid ones is the one secret in this system, because anyone holding it
could print a card that verifies. So the log never enters the repository, and
the script stops rather than let it.

Two further rules follow from the same thinking:

  - Only three fields ever leave this machine: status, issued and renews. The
    holder's name, their address and anything you wrote in the note column stay
    in the CSV. KV holds no personal data, so a leak of the namespace exposes
    which numbers exist and nothing about who holds them.

  - Every number is checked against the LQ check character before it is sent. A
    typo in the log would otherwise create a key the Worker can never match,
    and the holder would be told their real card does not exist.

The CSV columns:

    number    LQ-XXXX-XXXX. The check character must be right.
    status    active | inactive. Anything else is rejected rather than guessed.
    issued    YYYY-MM-DD, free text to you, never read by the Worker.
    renews    YYYY-MM-DD or blank. Shown by the checker only when active.
    holder    Stays local.
    email     Stays local.
    note      Stays local.

Revoking: set status to inactive and sync, or delete the row and sync with
--prune. Inactive says "this card was issued and is not current"; deleted says
"no such card". Prefer inactive — it is the truthful answer and it keeps the
number from ever being issued twice.

Both paths take a few minutes to show up. The Worker reads KV with a 300-second
cacheTtl and puts a 60-second edge cache in front of the answer, so allow about
six minutes before checking that a revocation has taken.
"""
import argparse
import csv
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LOG = os.path.join(HERE, "local", "citizens.csv")
WRANGLER_CONFIG = os.path.join(ROOT, "workers", "citizen-verify", "wrangler.jsonc")

# Mirror of assets/js/lqid.js, the Worker's parseCard, and the copy in
# build_idcard_draft.py. Four copies, deliberately: each runs somewhere the
# others cannot reach. Change one, change all four.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXY"   # 31 symbols: no I L O U Z
BODY = 7
STATUSES = ("active", "inactive")
TO_KV = ("status", "issued", "renews")          # everything else stays local

# The numbers in tools/citizens.example.csv. That file is committed, so it is
# readable at lovequay.com/tools/citizens.example.csv — syncing it unedited
# would publish two working cards. Refused by name rather than trusted to be
# noticed, because the copy-the-template-and-forget path is the obvious one.
EXAMPLES = {"3KQ7T2MH", "7W2PH9DF"}


def check_char(body):
    return ALPHABET[sum(ALPHABET.index(c) * (i + 1) for i, c in enumerate(body)) % 31]


def normalise(raw):
    s = re.sub(r"[^0-9A-Z]", "", str(raw or "").upper())
    if s.startswith("LQ"):
        s = s[2:]
    out = ""
    for c in s:
        c = {"I": "1", "L": "1", "O": "0", "U": "V"}.get(c, c)
        if c in ALPHABET:
            out += c
    return out


def parse_card(raw):
    """Returns the 8 characters, or None. Shape only — whether a card was ever
    issued is a question for the log, not for arithmetic."""
    d = normalise(raw)
    if len(d) != BODY + 1:
        return None
    if check_char(d[:BODY]) != d[BODY]:
        return None
    return d


def pretty(d):
    return "LQ-%s-%s" % (d[:4], d[4:])


def mint(taken):
    """A fresh card number that is not already in the log.

    secrets, not random: the number is the only thing standing between a
    stranger and a card that verifies, so it must not be guessable from the
    ones already issued. 31^7 is about 27 billion bodies, and the checker is
    rate limited, so scanning for a live one is not a practical attack.

    The check character is then arithmetic, not a choice — see lqid.js for why
    31 being prime makes it catch every single-character slip and every
    transposition of two neighbours."""
    while True:
        body = "".join(secrets.choice(ALPHABET) for _ in range(BODY))
        d = body + check_char(body)
        if d not in taken and d not in EXAMPLES:
            return d


# ------------------------------------------------------------------ safety ---

def assert_ignored(path):
    """Stop unless git ignores this file. See the note at the top of the file:
    everything committed here is served publicly, and the list of valid numbers
    is the one thing in the system that must not be."""
    try:
        r = subprocess.run(["git", "check-ignore", "-q", path],
                           cwd=ROOT, capture_output=True)
    except FileNotFoundError:
        sys.exit("git is not on PATH, so I cannot confirm the log is ignored. Stopping.")
    if r.returncode != 0:
        sys.exit(
            "REFUSING TO READ %s\n\n"
            "git does not ignore that path. Every file committed to this repo is\n"
            "served publicly by GitHub Pages, and a list of valid card numbers is\n"
            "the one secret here — anyone holding it could print a card that\n"
            "verifies.\n\n"
            "Keep the log in tools/local/, which .gitignore already covers." % path)


_WRANGLER = None


def wrangler(*args):
    """Run wrangler, however it happens to be installed here.

    A global install puts `wrangler` on PATH; a project install does not, and
    npx is then the only way in. Work it out once and say which was used, so a
    missing login is never mistaken for a missing binary."""
    global _WRANGLER
    if _WRANGLER is None:
        env = os.environ.get("WRANGLER")
        candidates = ([env.split()] if env else
                      [["wrangler"], ["npx", "--yes", "wrangler@latest"]])
        for cand in candidates:
            try:
                r = subprocess.run(cand + ["--version"], cwd=ROOT, capture_output=True,
                                   text=True, shell=(os.name == "nt"), timeout=180)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                continue
            if r.returncode == 0:
                _WRANGLER = cand
                break
        if _WRANGLER is None:
            sys.exit("Could not run wrangler. Install it (npm i -g wrangler), or set\n"
                     "WRANGLER to the command that works, e.g.\n"
                     '  WRANGLER="npx --yes wrangler@latest" python tools/sync_citizens.py')
    return subprocess.run(list(_WRANGLER) + list(args), cwd=ROOT,
                          capture_output=True, text=True, shell=(os.name == "nt"))


def namespace_id():
    text = io.open(WRANGLER_CONFIG, encoding="utf-8").read()
    text = re.sub(r"//[^\n]*", "", text)             # jsonc comments
    for ns in json.loads(text).get("kv_namespaces", []):
        if ns.get("binding") == "CARDS":
            return ns["id"]
    sys.exit("no CARDS namespace in %s" % WRANGLER_CONFIG)


# --------------------------------------------------------------------- log ---

def read_log(path):
    if not os.path.exists(path):
        sys.exit("no log at %s\n(copy tools/citizens.example.csv there to start one)" % path)
    assert_ignored(path)

    rows, problems, seen = {}, [], {}

    # Strip the comment block before csv sees it. DictReader takes the first
    # line it is given as the header, so leaving the leading # lines in made
    # every field name wrong and every row empty — silently, which is the worst
    # way for a file like this to fail. Real line numbers are carried along so
    # the problems below still point at the line you have to go and edit.
    with io.open(path, encoding="utf-8-sig", newline="") as fh:
        numbered = [(n, ln) for n, ln in enumerate(fh, start=1)
                    if ln.strip() and not ln.lstrip().startswith("#")]
    if not numbered:
        sys.exit("%s has no rows." % path)
    lines = [ln for _, ln in numbered]
    linenos = [n for n, _ in numbered][1:]                  # the header is gone

    for n, row in zip(linenos, csv.DictReader(lines)):
            raw = (row.get("number") or "").strip()
            if not raw:
                continue
            d = parse_card(raw)
            if not d:
                problems.append("line %d: %r is not a valid card number "
                                "(check character or length)" % (n, raw))
                continue
            if d in seen:
                problems.append("line %d: %s is already on line %d" % (n, pretty(d), seen[d]))
                continue
            seen[d] = n

            if d in EXAMPLES:
                problems.append("line %d: %s is one of the numbers from "
                                "tools/citizens.example.csv, which is published on the site. "
                                "Delete the example rows." % (n, pretty(d)))
                continue

            status = (row.get("status") or "").strip().lower()
            if status not in STATUSES:
                problems.append("line %d: %s has status %r, expected one of %s"
                                % (n, pretty(d), row.get("status"), " / ".join(STATUSES)))
                continue

            rec = {"status": status}
            for f in TO_KV[1:]:
                v = (row.get(f) or "").strip()
                if v:
                    rec[f] = v
            rows[d] = rec
    return rows, problems


def kv_existing(nsid):
    r = wrangler("kv", "key", "list", "--namespace-id", nsid,
                 "--remote", "--prefix", "card:")
    if r.returncode != 0:
        sys.exit("could not list the namespace:\n" + (r.stderr or r.stdout))
    out = r.stdout[r.stdout.index("["):] if "[" in r.stdout else "[]"
    return {k["name"][len("card:"):] for k in json.loads(out)}


def kv_write(nsid, pairs):
    """One bulk put. The temporary file carries card numbers, so it is written
    to the system temp directory and removed — never inside the repo."""
    fd, tmp = tempfile.mkstemp(suffix=".json", prefix="lq-cards-")
    try:
        with io.open(fd, "w", encoding="utf-8") as fh:
            json.dump([{"key": "card:" + d, "value": json.dumps(rec)}
                       for d, rec in sorted(pairs.items())], fh)
        r = wrangler("kv", "bulk", "put", tmp, "--namespace-id", nsid, "--remote")
    finally:
        os.remove(tmp)
    if r.returncode != 0:
        sys.exit("bulk put failed:\n" + (r.stderr or r.stdout))


def kv_delete(nsid, digits):
    fd, tmp = tempfile.mkstemp(suffix=".json", prefix="lq-cards-")
    try:
        with io.open(fd, "w", encoding="utf-8") as fh:
            json.dump(["card:" + d for d in sorted(digits)], fh)
        r = wrangler("kv", "bulk", "delete", tmp, "--namespace-id", nsid,
                     "--remote", "--force")
    finally:
        os.remove(tmp)
    if r.returncode != 0:
        sys.exit("bulk delete failed:\n" + (r.stderr or r.stdout))


# -------------------------------------------------------------------- main ---

def main():
    ap = argparse.ArgumentParser(description="Sync the hand-kept citizen log into KV.")
    ap.add_argument("--log", default=LOG, help="path to the CSV (default tools/local/citizens.csv)")
    ap.add_argument("--apply", action="store_true", help="actually write to KV")
    ap.add_argument("--prune", action="store_true",
                    help="also delete KV keys the log no longer lists")
    ap.add_argument("--check", metavar="NUMBER",
                    help="validate one number locally and exit; touches nothing")
    ap.add_argument("--new", nargs="?", type=int, const=1, metavar="N",
                    help="mint N unused card numbers and append them to the log "
                         "as active, then exit without syncing")
    args = ap.parse_args()

    if args.new is not None:
        if args.new < 1 or args.new > 200:
            sys.exit("--new takes 1 to 200.")
        rows, problems = read_log(args.log)
        if problems:
            print("Fix the log first — minting into a log with problems would "
                  "bury them.\n")
            for p in problems:
                print("  " + p)
            sys.exit(1)
        import datetime
        today = datetime.date.today().isoformat()
        minted = []
        for _ in range(args.new):
            d = mint(set(rows) | set(minted))
            minted.append(d)
        with io.open(args.log, "a", encoding="utf-8", newline="") as fh:
            for d in minted:
                fh.write("%s,active,%s,,,,\n" % (pretty(d), today))
        print("Added %d to %s:\n" % (len(minted), os.path.relpath(args.log, ROOT)))
        for d in minted:
            print("  " + pretty(d))
        print("\nFill in the holder, email and renewal date, then sync:"
              "\n  python tools/sync_citizens.py --apply")
        return

    if args.check:
        d = parse_card(args.check)
        if not d:
            sys.exit("%s is not a well-formed card number." % args.check)
        rows, _ = read_log(args.log)
        rec = rows.get(d)
        print("%s  %s" % (pretty(d), rec["status"] if rec else "not in the log"))
        return

    rows, problems = read_log(args.log)
    if problems:
        print("The log has %d problem%s. Nothing was sent.\n"
              % (len(problems), "" if len(problems) == 1 else "s"))
        for p in problems:
            print("  " + p)
        sys.exit(1)

    active = sum(1 for r in rows.values() if r["status"] == "active")
    print("%s: %d card%s, %d active, %d inactive"
          % (os.path.relpath(args.log, ROOT), len(rows), "" if len(rows) == 1 else "s",
             active, len(rows) - active))

    nsid = namespace_id()
    have = kv_existing(nsid)
    extra = have - set(rows)

    print("namespace %s currently holds %d" % (nsid, len(have)))
    for d in sorted(rows):
        print("  %-14s %-8s %s" % (pretty(d), rows[d]["status"],
                                   "" if d in have else "(new)"))
    for d in sorted(extra):
        print("  %-14s %s" % (pretty(d), "in KV, not in the log"))

    if not args.apply:
        print("\nDry run. Add --apply to write%s."
              % (", --prune to remove the %d above" % len(extra) if extra else ""))
        return

    kv_write(nsid, rows)
    print("\nwrote %d" % len(rows))
    if extra:
        if args.prune:
            kv_delete(nsid, extra)
            print("deleted %d" % len(extra))
        else:
            print("left %d in place (pass --prune to delete)" % len(extra))
    print("Allow about six minutes for the edge to catch up before re-checking a card.")


if __name__ == "__main__":
    main()
