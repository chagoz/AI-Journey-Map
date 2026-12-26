#!/usr/bin/env python3
"""Mechanical side of the AI Journey Map extraction. Python 3.9+, no packages.

The model reads the rules and the transcripts and decides what a beat is.
This script does everything else, so the model never opens data/corpus.json.

  corpus.py new --out DIR
      List every voice note not processed yet and save its exact transcript
      in DIR. DIR must be outside the repository: transcripts are private.

  corpus.py append DIR/new_beats.json --out DIR --model NAME [--dry-run]
      Add the bookkeeping fields, run the integrity checks, then update
      data/corpus.json and data/runs.json. If one check fails, nothing is
      written. With --dry-run, nothing is written in any case.

  corpus.py check
      Check the corpus and the run log as they stand.

new_beats.json holds one key per entry listed by `new`, and an empty list for
an entry with no beats:  {"Entry 63": [{...}, {...}], "Entry 64": []}
Leave out beat_id, schema_version, taxonomy_version, entry_ref, date and phase:
the script fills them in.

Environment, needed by `new` only:
  NOTION_TOKEN         a read-only Notion token
  NOTION_VOICE_NOTES   data source ID of the Voice notes database

data/runs.json has one record per processed entry. status is "extracted",
"no beats" or "skipped". date is the day it was processed. model is null when
it was not recorded.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "data" / "corpus.json"
RUNS = ROOT / "data" / "runs.json"

FIELDS = ["beat_id", "schema_version", "taxonomy_version", "entry_ref", "date",
          "emotion", "emotion_valence", "emotion_arousal", "pain_gain",
          "activity_type", "action", "verbatim", "job_to_be_done", "complexity",
          "subject", "open_question", "phase", "themes"]
FILLED = {"beat_id", "schema_version", "taxonomy_version", "entry_ref", "date", "phase"}
ENUMS = {
    "pain_gain": {"pain", "tension", "gain", "breakthrough"},
    "activity_type": {"building", "prompting", "reflecting", "observing others",
                      "hitting a limit", "discovering a capability"},
    "subject": {"self", "other", "self+other"},
}


def stop(message):
    sys.exit("STOP: " + message)


def dump(data):
    return json.dumps(data, indent=2, ensure_ascii=False)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def number(title):
    found = re.search(r"\d+", title)
    if not found:
        stop(f"no number in the entry title {title!r}")
    return int(found.group())


def beat_number(beat):
    return int(beat["beat_id"].split("_")[1])


def doc_version(name):
    title = (ROOT / "docs" / name).read_text(encoding="utf-8").splitlines()[0]
    found = re.search(r"\bv\d+\s*$", title)
    if not found:
        stop(f"no version in the title of docs/{name}")
    return found.group().strip()


def taxonomy_tags():
    text = (ROOT / "docs" / "taxonomy.md").read_text(encoding="utf-8")
    return set(re.findall(r"^### (#[\w-]+)\s*$", text, re.M))


# Notion, read only

def notion(path, body=None):
    request = urllib.request.Request(
        "https://api.notion.com/v1/" + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + os.environ["NOTION_TOKEN"],
                 "Notion-Version": "2025-09-03",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        stop(f"Notion answered {error.code} on {path.split('/')[0]}")
    except urllib.error.URLError as error:
        stop(f"Notion could not be reached: {error.reason}")


def plain(rich_text):
    return "".join(part["plain_text"] for part in rich_text)


def rows():
    cursor, result = None, []
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        page = notion(f"data_sources/{os.environ['NOTION_VOICE_NOTES']}/query", body)
        for row in page["results"]:
            title = plain(row["properties"]["Entry"]["title"]).strip()
            date = (row["properties"]["Date"]["date"] or {}).get("start")
            result.append({"entry": title, "date": date and date[:10], "id": row["id"]})
        cursor = page.get("next_cursor")
        if not page.get("has_more"):
            return result


def transcript(block_id):
    cursor, lines = None, []
    while True:
        path = f"blocks/{block_id}/children?page_size=100"
        page = notion(path + (f"&start_cursor={cursor}" if cursor else ""))
        for block in page["results"]:
            lines.append(plain(block[block["type"]].get("rich_text", [])))
            if block.get("has_children"):
                lines.append(transcript(block["id"]))
        cursor = page.get("next_cursor")
        if not page.get("has_more"):
            return "\n".join(lines)


# Checks. Each returns a list of problems. An empty list is a pass.

def check_verbatims(beats, texts):
    return [b["beat_id"] for b in beats
            if not b["verbatim"].strip() or b["verbatim"] not in texts[b["entry_ref"]]]


def check_tags(beats):
    known = taxonomy_tags()
    return [b["beat_id"] for b in beats
            if not isinstance(b["themes"], list) or not 1 <= len(b["themes"]) <= 3
            or len(set(b["themes"])) != len(b["themes"]) or set(b["themes"]) - known]


def check_versions(beats):
    want = (doc_version("extraction-rules.md"), doc_version("taxonomy.md"))
    return [b["beat_id"] for b in beats
            if (b["schema_version"], b["taxonomy_version"]) != want]


def check_sequence(corpus):
    return [b["beat_id"] for i, b in enumerate(corpus, 1) if b["beat_id"] != f"beat_{i:03d}"]


def check_fields(beats):
    problems = []
    for b in beats:
        bad = [f for f, allowed in ENUMS.items() if b[f] not in allowed]
        for f in ("emotion_valence", "emotion_arousal"):
            if type(b[f]) not in (int, float) or not -1 <= b[f] <= 1:
                bad.append(f)
        if type(b["complexity"]) is not int or not 1 <= b["complexity"] <= 5:
            bad.append("complexity")
        for f in ("emotion", "action"):
            if not isinstance(b[f], str) or not b[f].strip():
                bad.append(f)
        for f in ("job_to_be_done", "open_question"):
            if b[f] is not None and (not isinstance(b[f], str) or not b[f].strip()):
                bad.append(f)
        if isinstance(b["action"], str) and len(b["action"].split()) > 20:
            bad.append("action over 20 words")
        if isinstance(b["job_to_be_done"], str) and len(b["job_to_be_done"].split()) > 15:
            bad.append("job_to_be_done over 15 words")
        if bad:
            problems.append(f"{b['beat_id']}: {', '.join(bad)}")
    return problems


def report(results):
    for name, problems in results:
        print(f"{'FAIL' if problems else 'pass'}  {name}"
              + (f": {'; '.join(map(str, problems))}" if problems else ""))
    return not any(problems for _, problems in results)


# Commands

def outside_repo(folder):
    folder = Path(folder).resolve()
    if folder == ROOT or ROOT in folder.parents:
        stop("--out must be outside the repository: transcripts are private")
    return folder


def command_new(args):
    out = outside_repo(args.out)
    for name in ("NOTION_TOKEN", "NOTION_VOICE_NOTES"):
        if not os.environ.get(name):
            stop(f"{name} is not set")
    corpus = load(CORPUS)
    done = {r["entry"] for r in load(RUNS)} | {b["entry_ref"] for b in corpus}
    notes = rows()
    titles = [n["entry"] for n in notes]
    twice = sorted({t for t in titles if titles.count(t) > 1})
    if twice:
        stop(f"two rows share a title: {', '.join(twice)}")
    waiting = sorted((n for n in notes if n["entry"] not in done),
                     key=lambda n: (number(n["entry"]), n["entry"]))
    out.mkdir(parents=True, exist_ok=True)
    listed = []
    for i, note in enumerate(waiting, 1):
        if not note["date"]:
            stop(f"{note['entry']} has no date")
        text = transcript(note["id"])
        if not text.strip():
            stop(f"{note['entry']} has no transcript")
        name = f"{i:03d}.txt"
        (out / name).write_text(text, encoding="utf-8", newline="")
        listed.append({"entry": note["entry"], "date": note["date"], "file": name,
                       "sha256": hashlib.sha256(text.encode()).hexdigest()})
        print(f"{note['entry']} | {note['date']} | {len(text.split())} words | {out / name}")
    (out / "manifest.json").write_text(dump(listed), encoding="utf-8")
    if corpus:
        print(f"Last processed entry: {max(done, key=number)}. "
              f"Next beat_id: beat_{max(map(beat_number, corpus)) + 1:03d}.")
    print(f"{len(notes)} rows in Notion, {len(waiting)} to process.")


def command_append(args):
    out = outside_repo(args.out)
    before = CORPUS.read_text(encoding="utf-8")
    committed = subprocess.run(["git", "show", "HEAD:data/corpus.json"], cwd=ROOT,
                               capture_output=True, check=True).stdout.decode("utf-8")
    if before != committed:
        stop("data/corpus.json differs from the last commit")
    old, runs = json.loads(before), load(RUNS)
    if not old or before != dump(old):
        stop("data/corpus.json is empty or not in the expected format")

    listed = load(out / "manifest.json")
    new = load(Path(args.beats))
    expected = [note["entry"] for note in listed]
    if set(new) != set(expected):
        stop("entries do not match the list from `new`: "
             + ", ".join(sorted(set(new) ^ set(expected))))
    again = set(expected) & ({b["entry_ref"] for b in old} | {r["entry"] for r in runs})
    if again:
        stop("already processed: " + ", ".join(sorted(again)))

    schema, taxonomy = doc_version("extraction-rules.md"), doc_version("taxonomy.md")
    next_id = max(beat_number(b) for b in old) + 1
    texts, beats = {}, []
    for note in listed:
        text = (out / note["file"]).read_bytes().decode("utf-8")
        if hashlib.sha256(text.encode()).hexdigest() != note["sha256"]:
            stop(f"the saved transcript of {note['entry']} was changed")
        texts[note["entry"]] = text
        for raw in new[note["entry"]]:
            wrong = set(raw) ^ (set(FIELDS) - FILLED)
            if wrong:
                stop(f"{note['entry']}: missing or unexpected fields: {', '.join(sorted(wrong))}")
            full = dict(raw, beat_id=f"beat_{next_id:03d}", schema_version=schema,
                        taxonomy_version=taxonomy, entry_ref=note["entry"],
                        date=note["date"], phase=None)
            beats.append({field: full[field] for field in FIELDS})
            next_id += 1

    corpus = old + beats
    after = dump(corpus)
    kept = before[:-len("\n]")]
    passed = report([
        ("existing records byte-identical", [] if after.startswith(kept) else ["changed"]),
        ("verbatims exact", check_verbatims(beats, texts)),
        ("tags in taxonomy, 1 to 3 per beat", check_tags(beats)),
        ("versions match the docs", check_versions(beats)),
        ("beat_ids continuous", check_sequence(corpus)),
        ("valid JSON and UTF-8", [] if json.loads(after.encode("utf-8")) == corpus else ["changed"]),
        ("field values allowed by the rules", check_fields(beats)),
    ])
    for note in listed:
        print(f"{note['entry']}: {len(new[note['entry']])} beats")
    print(f"{len(beats)} new beats, {len(corpus)} in total.")
    if not passed:
        stop("a check failed, nothing written")
    if args.dry_run:
        print("Dry run, nothing written.")
        return
    today = datetime.date.today().isoformat()
    logged = {r["entry"] for r in runs}
    for entry in dict.fromkeys(b["entry_ref"] for b in old):
        if entry not in logged:  # added to the corpus without this script
            runs.append({"entry": entry, "status": "extracted",
                         "beats": sum(b["entry_ref"] == entry for b in old),
                         "date": None, "model": None})
    for entry in expected:
        runs.append({"entry": entry, "status": "extracted" if new[entry] else "no beats",
                     "beats": len(new[entry]), "date": today, "model": args.model})
    CORPUS.write_text(after, encoding="utf-8", newline="")
    RUNS.write_text(dump(runs) + "\n", encoding="utf-8", newline="")
    print("Written: data/corpus.json, data/runs.json")


def command_check(_):
    corpus, runs = load(CORPUS), load(RUNS)
    counts = {}
    for b in corpus:
        counts[b["entry_ref"]] = counts.get(b["entry_ref"], 0) + 1
    names = [r["entry"] for r in runs]
    passed = report([
        ("tags in taxonomy, 1 to 3 per beat", check_tags(corpus)),
        ("beat_ids continuous", check_sequence(corpus)),
        ("run log has no duplicates", sorted({n for n in names if names.count(n) > 1})),
        ("run log matches the corpus",
         [r["entry"] for r in runs if r["beats"] != counts.get(r["entry"], 0)]),
    ])
    missing = [e for e in counts if e not in names]
    if missing:
        print("note  in the corpus but not in the run log: " + ", ".join(missing))
    print(f"{len(corpus)} beats, {len(runs)} entries logged.")
    if not passed:
        stop("a check failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new")
    new.add_argument("--out", required=True)
    append = commands.add_parser("append")
    append.add_argument("beats")
    append.add_argument("--out", required=True)
    append.add_argument("--model", required=True)
    append.add_argument("--dry-run", action="store_true")
    commands.add_parser("check")
    args = parser.parse_args()
    {"new": command_new, "append": command_append, "check": command_check}[args.command](args)


if __name__ == "__main__":
    main()
