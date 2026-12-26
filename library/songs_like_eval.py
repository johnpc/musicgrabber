"""Songs like this one: the blind test set (design Part B, section 7).

Lives under library/ rather than scripts/ because the image copies packages,
not scripts. Run it inside the container, from its working directory:

    docker exec music-grabber python3 -m library.songs_like_eval pool "Massive Attack/Mezzanine/03 Teardrop.flac"
    docker exec music-grabber python3 -m library.songs_like_eval pool SEED_PATH --new
    docker exec music-grabber python3 -m library.songs_like_eval score --holdout teardrop hurt

pool SEED_PATH
    Writes /data/songs-like-eval/<seed-slug>.md: a shuffled checklist of owned
    candidates from a deliberately wide pool (the current top picks, the top
    few by each single signal, so a good track the blend misses still gets a
    label, and the closest few the floor turns away), and with --new the new tracks Apple Music suggests as well. Nothing
    says where a track ranked. Beside it, <seed-slug>.key.json maps each
    opaque id back to its track; do not peek while labelling.

    Label each line by deleting the two words that do not apply:

        - [ ] good / meh / wrong :: 3f9c2a1b :: Portishead - Roads     (unlabelled)
        - [x] good :: 3f9c2a1b :: Portishead - Roads                  (good)

    A line with none or more than one of good, meh, and wrong left counts as
    unlabelled. The tick box is for your own benefit and is ignored.

score [--holdout SEED ...] [--exclude SEED ...]
    Reads every labelled file, ranks each seed again with the code as it is
    now, and reports per seed:
      good@5     labelled-good tracks among the five picks after the seed
      wrong@25   labelled-wrong tracks anywhere in a 25-track owned mix
      unknown    tracks in that mix that have no label yet (relabel if high)
      spread     distinct artists divided by tracks in the mix
      recall     labelled-good owned tracks still present in the wide pool
    --holdout names seeds (slug or path, any part of it) kept out of tuning;
    they are totalled separately so a tweak that only flatters the tuning set
    shows up. --exclude leaves selected seeds out of both groups. Common
    options: --dir (default /data/songs-like-eval) and
    --user (the account id; default the single-user account).

Nothing here writes to the library or the database; it only reads them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
from pathlib import Path

from core.constants import DB_PATH
from library import songs_like, sound_analysis

DEFAULT_DIR = DB_PATH.parent / "songs-like-eval"
POOL_TOP = 30           # the blended ranking's own top
POOL_PER_SIGNAL = 8     # plus this many leaders by each single signal
POOL_NEAR_MISSES = 6    # and the best few the floor turns away, to tune the floor by
NEW_POOL = 20
NEW_BUDGET_S = 30.0
_LINE_RE = re.compile(r"^\s*-\s*\[[ xX]?\]\s*(?P<labels>.*?)::\s*(?P<id>[0-9a-f]{8})\b")
_LABELS = ("good", "meh", "wrong")


def opaque_id(seed: str, identity: str) -> str:
    return hashlib.blake2s(f"{seed}\0{identity}".encode(), digest_size=4).hexdigest()


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "seed"


def wide_pool(user_id: str | None, seed: str) -> tuple[dict, list[dict]] | None:
    """The seed row and the owned candidates worth labelling, best guess first."""
    ranked = songs_like._rank_owned(user_id, seed, floor=False)
    if ranked is None:
        return None
    seed_row, _, ctx, candidates, _ = ranked
    chosen: dict[str, dict] = {}

    def take(ordered, count):
        taken = 0
        for c in ordered:
            if taken >= count:
                break
            if songs_like._eligible(c, ctx):
                chosen.setdefault(c["row"]["relative_path"], c)
                taken += 1

    take((c for c in candidates if c["passes"]), POOL_TOP)
    take((c for c in candidates if not c["passes"]), POOL_NEAR_MISSES)
    for signal in ("sound", "mood", "genre", "energy", "tempo"):
        take(sorted((c for c in candidates if signal in c["parts"]), key=lambda c: -c["parts"][signal][0]),
             POOL_PER_SIGNAL)
    mix = songs_like.owned_mix(user_id, seed, new_slots=0) or {"owned": [], "reserve": []}
    by_path = {c["row"]["relative_path"]: c for c in candidates}
    for track in mix["owned"][1:] + mix["reserve"]:
        if track["path"] in by_path:
            chosen.setdefault(track["path"], by_path[track["path"]])
    return seed_row, list(chosen.values())


def _hand_over(path: Path) -> None:
    """Give a written file to whoever owns /data, so it can be edited from the host."""
    try:
        owner = DB_PATH.parent.stat()
        os.chown(path, owner.st_uid, owner.st_gid)
    except OSError:
        pass


def cmd_pool(args) -> int:
    # A seed outside the pilot is analysed now, so its pool tests sound, not just tags.
    heard = sound_analysis.analyse_one(songs_like._music_root(args.user), args.seed)
    if heard and heard != "already":
        print(f"Analysed the seed first ({heard})")
    found = wide_pool(args.user, args.seed)
    if found is None:
        print(f"{args.seed} is not in the library index", file=sys.stderr)
        return 1
    seed_row, candidates = found
    items: dict[str, dict] = {}
    for c in candidates:
        row = c["row"]
        identity = f"owned:{row['relative_path']}"
        items[opaque_id(args.seed, identity)] = {
            "kind": "owned", "path": row["relative_path"],
            "artist": row.get("artist") or "", "title": row.get("title") or ""}
    if args.new:
        mix = songs_like.owned_mix(args.user, args.seed) or {"owned": []}
        for item in songs_like.new_candidates(args.user, args.seed, mix, limit=NEW_POOL, budget_s=NEW_BUDGET_S):
            identity = f"new:{item['apple_id']}"
            items[opaque_id(args.seed, identity)] = {
                "kind": "new", "apple_id": item["apple_id"],
                "artist": item["artist"], "title": item["title"]}
    order = list(items)
    random.shuffle(order)
    name = slug(f"{seed_row.get('artist') or ''} {seed_row.get('title') or Path(args.seed).stem}")
    folder = Path(args.dir)
    folder.mkdir(parents=True, exist_ok=True)
    checklist = folder / f"{name}.md"
    lines = [f"# Songs like {seed_row.get('artist') or '?'} - {seed_row.get('title') or args.seed}", "",
             "Delete the two labels that do not apply on each line.", ""]
    lines += [f"- [ ] good / meh / wrong :: {i} :: {items[i]['artist']} - {items[i]['title']}" for i in order]
    checklist.write_text("\n".join(lines) + "\n", encoding="utf-8")
    key = folder / f"{name}.key.json"
    key.write_text(json.dumps({"seed": args.seed, "user": args.user, "items": items}, indent=1), encoding="utf-8")
    for path in (checklist, key):
        _hand_over(path)
    print(f"{len(items)} tracks to label in {checklist}")
    return 0


def read_labels(checklist: Path) -> dict[str, str]:
    labels = {}
    for line in checklist.read_text(encoding="utf-8").splitlines():
        match = _LINE_RE.match(line)
        if not match:
            continue
        words = set(re.findall(r"\b(good|meh|wrong)\b", match["labels"].lower()))
        if len(words) == 1:
            labels[match["id"]] = words.pop()
    return labels


def score_seed(key: dict, labels: dict[str, str]) -> dict:
    seed, user = key["seed"], key.get("user")
    label_of = {f"{item['kind']}:{item.get('path') or item.get('apple_id') or item.get('deezer_id')}": labels.get(i)
                for i, item in key["items"].items()}
    mix = songs_like.owned_mix(user, seed, new_slots=0)
    if mix is None:
        return {"seed": seed, "missing": True}
    picks = mix["owned"][1:25]
    marks = [label_of.get(f"owned:{t['path']}") for t in picks]
    pool = wide_pool(user, seed)
    pooled = {c["row"]["relative_path"] for c in (pool[1] if pool else [])}
    good = [item["path"] for i, item in key["items"].items()
            if item["kind"] == "owned" and labels.get(i) == "good"]
    return {
        "seed": seed,
        "good@5": sum(1 for m in marks[:5] if m == "good"),
        "wrong@25": sum(1 for m in marks if m == "wrong"),
        "unknown": sum(1 for m in marks if m is None),
        "spread": len({t["artist"].casefold() for t in mix["owned"]}) / max(1, len(mix["owned"])),
        "recall": (sum(1 for p in good if p in pooled) / len(good)) if good else None,
        "labelled": sum(1 for v in labels.values() if v),
    }


def _row(result: dict) -> str:
    if result.get("missing"):
        return f"  {result['seed']}: no longer in the library index"
    recall = "n/a" if result["recall"] is None else f"{result['recall']:.0%}"
    return (f"  good@5 {result['good@5']}/5  wrong@25 {result['wrong@25']:2d}  unknown {result['unknown']:2d}  "
            f"spread {result['spread']:.2f}  recall {recall:>4}  ({result['labelled']} labels)  {result['seed']}")


def cmd_score(args) -> int:
    folder = Path(args.dir)
    held = [h.casefold() for h in args.holdout or []]
    excluded = [name.casefold() for name in args.exclude or []]
    groups: dict[str, list[dict]] = {"tuning": [], "holdout": []}
    for checklist in sorted(folder.glob("*.md")):
        key_path = checklist.with_suffix(".key.json")
        if not key_path.is_file():
            continue
        key = json.loads(key_path.read_text(encoding="utf-8"))
        slug = checklist.stem.casefold()
        seed = key["seed"].casefold()
        if any(name in slug or name in seed for name in excluded):
            continue
        labels = {item_id: label for item_id, label in read_labels(checklist).items() if item_id in key["items"]}
        if not labels:
            continue
        result = score_seed(key, labels)
        is_held = any(h in slug or h in seed for h in held)
        groups["holdout" if is_held else "tuning"].append(result)
    if not any(groups.values()):
        print(f"No labelled checklists in {folder}")
        return 1
    for name, results in groups.items():
        if not results:
            continue
        print(f"{name} ({len(results)} seeds)")
        for result in results:
            print(_row(result))
        scored = [r for r in results if not r.get("missing")]
        if scored:
            recalls = [r["recall"] for r in scored if r["recall"] is not None]
            print(f"  total: good@5 {sum(r['good@5'] for r in scored)}/{5 * len(scored)}, "
                  f"wrong@25 {sum(r['wrong@25'] for r in scored)}, "
                  f"mean spread {sum(r['spread'] for r in scored) / len(scored):.2f}, "
                  f"mean recall {(sum(recalls) / len(recalls)) if recalls else 0:.0%}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m library.songs_like_eval",
                                     description="Blind labels for Songs like this one.")
    parser.add_argument("--dir", default=str(DEFAULT_DIR), help="where checklists live")
    parser.add_argument("--user", default=None, help="account id (default: single-user)")
    commands = parser.add_subparsers(dest="command", required=True)
    pool = commands.add_parser("pool", help="write a blind checklist for one seed")
    pool.add_argument("seed", help="the seed's path relative to the music folder")
    pool.add_argument("--new", action="store_true", help="add new tracks from Apple Music (slow)")
    score = commands.add_parser("score", help="score every labelled checklist")
    score.add_argument("--holdout", nargs="*", default=[], help="seeds held back from tuning")
    score.add_argument("--exclude", nargs="+", default=[], help="seeds to leave out of the scores")
    args = parser.parse_args(argv)
    return cmd_pool(args) if args.command == "pool" else cmd_score(args)


if __name__ == "__main__":
    sys.exit(main())
