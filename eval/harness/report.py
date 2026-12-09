"""Turn eval/results/*.json into results/SUMMARY.md and PNG plots.   python -m harness.report

Reads only what the experiments wrote; trials that errored are listed, never counted.
"""
import json
import statistics
from collections import defaultdict

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap

from .rq3 import CONFIGS
from .stack import RESULTS

MODES = ["main", "A", "B", "C", "final"]
LABEL = {"main": "pre-integration 056393f", "A": "A one-shot", "B": "B retries", "C": "C + guards", "final": "final 0b55d92"}
COLOR = {"A": "#257de0", "B": "#f47230", "C": "#00b894", "main": "#f2a600", "final": "#7a52cc"}
INK, MUTED = "#1f1f1e", "#6f6e69"
BLUES = LinearSegmentedColormap.from_list("blues", ["#f4f8fe", "#9dc8f7", "#338ced", "#0e3d7e"])


def load(pattern):
    rows = []
    for path in sorted(RESULTS.glob(pattern)):
        data = json.loads(path.read_text())
        rows += data["rows"] if isinstance(data, dict) else data
    return rows


def percentile(values, q):
    values = sorted(values)
    if not values:
        return None
    position = (len(values) - 1) * q
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def fmt(value, digits=1):
    return "-" if value is None else f"{value:.{digits}f}"


def table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return "\n".join(lines + ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]) + "\n"


def heatmap(name, title, row_names, modes, values, texts):
    """values in [0, 1] drive the shade (darker = worse); texts are printed in the cells."""
    fig, ax = plt.subplots(figsize=(1.6 + 1.5 * len(modes), 0.9 + 0.38 * len(row_names)), dpi=160)
    ax.imshow(values, cmap=BLUES, vmin=0, vmax=1, aspect="auto")
    for i, row in enumerate(texts):
        for j, text in enumerate(row):
            ax.text(j, i, text, ha="center", va="center", fontsize=8,
                    color="white" if values[i][j] > 0.55 else INK)
    ax.set_xticks(range(len(modes)), [LABEL[m] for m in modes], fontsize=8, color=INK)
    ax.set_yticks(range(len(row_names)), row_names, fontsize=8, color=INK)
    ax.xaxis.tick_top()
    ax.tick_params(length=0)
    ax.set_xticks([x - 0.5 for x in range(1, len(modes))], minor=True)
    ax.set_yticks([y - 0.5 for y in range(1, len(row_names))], minor=True)
    ax.grid(which="minor", color="white", linewidth=2)
    ax.tick_params(which="minor", length=0)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.set_title(title, fontsize=9, color=INK, loc="left", pad=22)
    fig.tight_layout()
    fig.savefig(RESULTS / f"{name}.png")
    plt.close(fig)


COUNTS = ("residue_rows", "rows_left_incomplete", "stale_writes", "readable", "collateral", "profile_drift")


def rq1() -> str:
    rows = load("rq1_*.json")
    if not rows:
        return ""
    errors = [r for r in rows if "error" in r]
    cells = defaultdict(list)
    for r in rows:
        if "error" not in r:
            cells[r["scenario"], r["mode"]].append(r)
    scenarios = list(dict.fromkeys(r["scenario"] for r in rows))
    modes = [m for m in MODES if any(k[1] == m for k in cells)]

    values, texts, detail = [], [], []
    for s in scenarios:
        value_row, text_row = [], []
        for m in modes:
            trials = cells[s, m]
            n = len(trials)
            leaked = sum(t["residue_rows"] > 0 for t in trials)
            incomplete = sum(t["completed"] < t["requested"] for t in trials)
            value_row.append(leaked / n if n else 0)
            text_row.append(f"{leaked}/{n}" + (f" ({incomplete} incompl.)" if incomplete else "") if n else "-")
            detail.append([s, LABEL[m], n, leaked, incomplete] + [
                sum(t[k] for t in trials)
                for k in COUNTS])
        values.append(value_row)
        texts.append(text_row)
    heatmap("rq1_leftovers", "Trials with data left after reported completion", scenarios, modes, values, texts)

    totals, queued = [], []
    for m in modes:
        trials = [t for (s, mode), ts in cells.items() if mode == m for t in ts]
        left = sum(t["residue_rows"] for t in trials)
        in_outbox = sum(n for t in trials for table, n in t["residue_by_table"].items() if table.endswith(".outbox"))
        if left:
            queued.append(f"{in_outbox} of {left} for {LABEL[m]}")
        totals.append([LABEL[m], len(trials), sum(t["residue_rows"] > 0 for t in trials),
                       f"{sum(t['completed'] for t in trials)}/{sum(t['requested'] for t in trials)}"] + [
            sum(t[k] for t in trials) for k in COUNTS])
    columns = ["rows left after completion", "rows left (incomplete)", "inserts after committed tombstone",
               "readable after completion", "collateral", "profile drift"]
    text = "## RQ1 correctness and resurrection\n\n"
    text += ("\"Inserts after committed tombstone\" does not include writes that started before the tombstone "
             "committed and committed after it; those show up only as rows left.\n\n"
             "Rows left counts every database row that still names or contains the user, including message "
             "payloads kept in outbox tables after sending; those are queued copies, not application records. "
             "Exception: tombstones, dedupe ids and coordinator records are meant to be retained (they keep the "
             "user id) and count only if they contain personal text. "
             f"Outbox rows among rows left after completion: {', '.join(queued) or 'none'}.\n\n"
             "A, B and C run the evaluation's reference implementation (overlay/cascade.patch) on the pinned "
             "application, not the team's released code.\n\n")
    text += table(["mode", "trials", "trials with leftovers", "deletions completed", *columns], totals)
    text += "\n" + table(["scenario", "mode", "trials", "with leftovers", "incomplete", *columns], detail)
    if errors:
        text += f"\nHarness errors (excluded): {[(e['mode'], e['scenario'], e['seed'], e['error']) for e in errors]}\n"
    return text


def rq2() -> str:
    rows = load("rq2_*.json")
    if not rows:
        return ""
    errors = [r for r in rows if "error" in r]
    cells = defaultdict(list)
    for r in rows:
        if "error" not in r:
            cells[r["fault"], r["mode"]].append(r)
    faults = list(dict.fromkeys(r["fault"] for r in rows))
    modes = [m for m in MODES if any(k[1] == m for k in cells)]

    values, texts, detail = [], [], []
    for f in faults:
        value_row, text_row = [], []
        for m in modes:
            trials = cells[f, m]
            ops = [o for t in trials for o in t["operations"]]
            done = [o for o in ops if o["completed"]]
            value_row.append(1 - len(done) / len(ops) if ops else 0)
            text_row.append(f"{100 * len(done) / len(ops):.0f}%" if ops else "-")
            if not ops:
                continue
            seconds = [o["seconds"] for o in done]
            recovery = [o["after_recovery"] for o in done]
            detail.append([
                f, LABEL[m], len(trials), f"{len(done)}/{len(ops)}", len(ops) - len(done),
                fmt(percentile(seconds, .5)), fmt(percentile(seconds, .95)),
                fmt(percentile(recovery, .5)), fmt(percentile(recovery, .95)),
                fmt(sum(o["requests"] for o in ops) / len(ops), 2),
                sum(t["residue_after_completion"] for t in trials),
                sum(t["rows_left_incomplete"] for t in trials),
                sum(t["collateral"] for t in trials),
            ])
        values.append(value_row)
        texts.append(text_row)
    heatmap("rq2_completion", "Deletions completed within 120 s of the fault ending (shade = incomplete)",
            faults, modes, values, texts)

    text = ("## RQ2 failures\n\nTimes in seconds, completed deletions only; incomplete ones are counted separately. "
            "A is the team's single-worker queue with one request per service and no retry, so requests the worker "
            "has not reached yet when a fault ends still succeed. Because the task is stored, a request interrupted by "
            "a coordinator restart is sent again (not counted in requests), also in A. A request that timed out can "
            "still be executed later, so an 'incomplete' deletion may have left no rows. Main's 5th and last attempt "
            "comes about 30 s after the first, so its 30 s outage result is borderline. "
            "The main, A, B and C stacks ran concurrently on one machine, so p95 values are indicative only; the final stack ran alone, "
            "on another day, so its rows are not like-for-like with them. After the 60 s outage final completes later than C "
            "(p50 65.6 s against 62.5 s, 5.6 s against 2.6 s after recovery), consistent with its coordinator marking the "
            "target partial after 5 attempts and requeueing it on a 5 s health check (not isolated). "
            "No writes happen during these faults, so RQ2 says nothing about write guards. RQ1 and RQ2 were run "
            "before reset() began killing in-flight requests between trials; they recorded no harness errors.\n\n")
    text += table(["fault", "mode", "trials", "completed", "incomplete", "p50 total", "p95 total",
                   "p50 after recovery", "p95 after recovery", "service requests/deletion",
                   "rows left after completion", "rows left (incomplete)", "collateral"], detail)
    if errors:
        text += f"\nHarness errors (excluded): {[(e['mode'], e['fault'], e['seed'], e['error']) for e in errors]}\n"
    return text


def overhead_rows(rows, new, base):
    """`new` minus `base` for the same size, operation, load and repetition. Sizes are combined within a
    repetition first, because only the repetitions are separate runs."""
    paired = {(r["mode"], r["users"], r["records"], r["op"], r["load"], r["repetition"]): r
              for r in rows if r["op"] != "delete"}
    differences = defaultdict(lambda: defaultdict(list))
    for key, a in paired.items():
        b = paired.get((base, *key[1:]))
        if key[0] == new and b:
            differences[key[3], key[4]][key[5]].append((
                a["p50_ms"] - b["p50_ms"], a["p95_ms"] - b["p95_ms"],
                100 * (a["throughput"] / b["throughput"] - 1)))
    overhead = []
    for (op, level), by_repetition in sorted(differences.items()):
        p50, p95, rate = ([statistics.median(x[i] for x in d) for d in by_repetition.values()] for i in range(3))
        overhead.append([
            op, level, len(p50), f"{statistics.median(p50):+.1f} [{min(p50):+.1f} to {max(p50):+.1f}]",
            f"{statistics.median(p95):+.1f}",
            f"{statistics.median(rate):+.0f}% [{min(rate):+.0f} to {max(rate):+.0f}]" if level == "closed8"
            else "(fixed rate)",
            f"{sum(v > 0 for v in p50)}/{len(p50)}"])
    return overhead


def overhead_header(new):
    return ["operation", "load", "repetitions", "p50 ms", "p95 ms", "throughput", f"repetitions with {new} slower"]


def rq3() -> str:
    # Delete rows inside rq3_*.json come from older runs on data grown by the load tests; not used.
    rows = [r for r in load("rq3_*.json") if r["op"] != "delete"] + load("rq3del_*.json")
    if not rows:
        return ""
    cells = defaultdict(list)
    for r in rows:
        cells[r["users"], r["records"], r["op"], r.get("load", ""), r["mode"]].append(r)
    modes = [m for m in MODES if any(k[4] == m for k in cells)]

    def spread(trials, key, digits=1):
        values = [t[key] for t in trials if t.get(key) is not None]
        if not values:
            return "-"
        return f"{statistics.median(values):.{digits}f} [{min(values):.{digits}f}-{max(values):.{digits}f}]"

    latency, deletion = [], []
    for (users, records, op, level, mode), trials in sorted(cells.items(), key=lambda k: (k[0][:4], MODES.index(k[0][4]))):
        if op == "delete":
            direct = " / ".join(fmt(statistics.median(t["direct_median_ms"][s] for t in trials))
                                for s in ("shop", "delivery", "marketing"))
            metadata = statistics.median(sum(t["metadata_bytes"].values()) for t in trials)
            deletion.append([users, records, LABEL[mode], len(trials), direct, spread(trials, "median_s", 2),
                             f"{sum(t['completed'] for t in trials)}/{sum(t['requested'] for t in trials)}",
                             spread(trials, "requests_per_deletion", 2), f"{metadata / users:.0f}"])
        else:
            latency.append([users, records, op, level, LABEL[mode], len(trials), spread(trials, "throughput", 0),
                            spread(trials, "p50_ms"), spread(trials, "p95_ms"), sum(t["errors"] for t in trials)])

    # Plot: fixed-rate latency at the largest configuration, median over repetitions with min-max.
    ops = list(dict.fromkeys(r["op"] for r in rows if r["op"] != "delete"))
    if ops:
        users, records = max((r["users"], r["records"]) for r in rows if r["op"] != "delete")
        fig, axes = plt.subplots(1, 2, figsize=(9, 3.4), dpi=160, sharey=True)
        for ax, key, title in zip(axes, ("p50_ms", "p95_ms"), ("median latency (ms)", "95th percentile (ms)")):
            for offset, mode in enumerate(modes):
                for i, op in enumerate(ops):
                    values = [t[key] for t in cells[users, records, op, "open25", mode]]
                    if not values:
                        continue
                    y = i + (offset - (len(modes) - 1) / 2) * 0.22
                    ax.plot([min(values), max(values)], [y, y], color=COLOR[mode], linewidth=2)
                    ax.plot(statistics.median(values), y, "o", color=COLOR[mode], markersize=6,
                            label=LABEL[mode] if i == 0 else None)
            ax.set_title(title, fontsize=9, color=INK, loc="left")
            ax.set_xlim(left=0)
            ax.grid(axis="x", color="#e6e5df", linewidth=0.8)
            ax.tick_params(labelsize=8, colors=MUTED, length=0)
            for spine in ax.spines.values():
                spine.set_visible(False)
        axes[0].set_yticks(range(len(ops)), ops)
        axes[0].invert_yaxis()
        axes[0].legend(fontsize=8, frameon=False)
        fig.suptitle(f"{users} users, {records} records each, 25 requests/s (dot: median of repetitions, bar: range)",
                     fontsize=9, color=INK, x=0.01, ha="left")
        fig.tight_layout()
        fig.savefig(RESULTS / "rq3_latency.png")
        plt.close(fig)

    overhead = overhead_rows(rows, "C", "B")

    text = ("## RQ3 cost\n\nMedian over repetitions [min-max]. B = guards off, C = guards on. Relays are stopped "
            "during measurement; each load point is 4 s after 1 s warm-up. The guards check writes only; the "
            "reference implementation adds no read-path check, so the read rows are a control that shows the "
            "noise level. That noise is small at fixed rates but large at closed8, where read differences can be "
            "as big as the write differences, so closed8 overhead is the weaker evidence. Treat p95 and closed8 "
            "figures as indicative only. The forward_delivery and forward_marketing operations time the "
            "receiving service's /ingest request only, not the relay or the end-to-end propagation.\n\n")
    if overhead:
        text += ("### Guard overhead (C minus B per repetition, median over sizes)\n\n" + table(
            overhead_header("C"), overhead) + "\n### All measurements\n\n")
    if latency:
        text += table(["users", "records", "operation", "load", "mode", "reps", "req/s", "p50 ms", "p95 ms", "errors"],
                      latency)
    text += ("\n### Deletion cost (freshly seeded data)\n\nEnd-to-end time is a burst of 20 deletions through "
             "one coordinator worker that polls every 1 s when idle; it varies with that timing and is not a "
             "measure of guard cost. Main is not a proposal mode. Its coordinator gives up after 5 s while the "
             "service keeps working, so its slow requests overlap. At 10000 users with 5 records, main has fewer "
             "repetitions than at the other sizes because a direct marketing delete in the others took longer than "
             "the harness's 30 s timeout, so its figure there understates the cost. B and C delete faster than "
             "main because the reference patch changes the delete path itself (marketing recomputes only the "
             "profiles of the deleted user's co-owners instead of every remaining owner's), not because of "
             "retries or guards. The metadata "
             "column is measured on the seeded data BEFORE any deletion, so it contains no tombstones; see the "
             "next table for what deletion leaves behind.\n")
    text += "\n" + table(["users", "records", "mode", "reps", "direct delete ms (shop/delivery/marketing)",
                          "end-to-end median s", "completed", "service requests/deletion",
                          "metadata bytes/user before deletion"], deletion)
    return text + storage()


KEPT = {"tombstones": {"user_state"}, "dedupe ids": {"processed_messages"},
        "coordinator records": {"deletion_tasks", "deletion_targets"}}


def storage() -> str:
    """What remains after every user was deleted (harness.storage)."""
    results = load("rq3tomb_*.json")
    if not results:
        return ""

    def total(sizes, names=None, key="bytes"):
        return sum(v[key] for k, v in sizes.items() if names is None or k.split(".")[1] in names)

    rows = []
    for r in sorted(results, key=lambda r: (r["users"], r["records"], MODES.index(r["mode"]))):
        users, after = r["users"], r["compacted"]
        kept = [f"{total(after, names) / users:.0f} ({total(after, names, 'rows') / users:g} rows)"
                for names in KEPT.values()]
        rest = total(after) - sum(total(after, names) for names in KEPT.values())
        other_rows = total(after, key="rows") - sum(total(after, names, "rows") for names in KEPT.values())
        rows.append([users, r["records"], LABEL[r["mode"]], r["residue_rows"], other_rows, *kept,
                     f"{rest / users:.0f}", f"{total(after) / users:.0f}",
                     f"{total(r['before']) / users:.0f}", f"{total(r['as_left']) / users:.0f}"])
    text = ("\n### Storage left after deleting every user\n\nBytes per deleted user, including indexes, one run per "
            "size. 'Compacted' is after VACUUM FULL; 'before vacuum' is what PostgreSQL held right after the last "
            "deletion and depends on autovacuum timing. 'Empty tables' is the fixed size of tables with no rows "
            "left. Tombstones and dedupe ids are never expired by this implementation. Backups and write-ahead "
            "logs are not measured.\n\n")
    for mode in sorted({r["mode"] for r in results}, key=MODES.index):
        measured = {(r["users"], r["records"]) for r in results if r["mode"] == mode}
        missing = [f"{users} users x {records} records" for users, records in CONFIGS
                   if (users, records) not in measured]
        if missing:
            text += f"Not measured for {LABEL[mode]}: {', '.join(missing)}.\n\n"
    return text + table(
        ["users", "records", "mode", "rows with user data (verifier)", "rows in other tables",
         "tombstones", "dedupe ids", "coordinator records", "empty tables", "total compacted",
         "total before deletion (all data)", "total before vacuum"], rows)


def final_vs_c() -> str:
    """Request and deletion cost of the final application against mode C, from the paired run in results/paired/
    (both modes alternated on one machine with the same library versions; see eval/README.md)."""
    folder = RESULTS / "paired"
    rows = []
    for path in sorted(folder.glob("rq3_*.json")):
        rows += json.loads(path.read_text())["rows"]
    if not rows:
        return ""
    text = ("\n## Final application against mode C (paired run)\n\nBoth modes were measured in alternating "
            "repetitions on one machine, in a throwaway clone, with the library versions in the final "
            "application's requirements files (so C here differs from the committed C runs above in those "
            "versions and in being re-measured). Differences are final minus C, per repetition and size, median "
            f"over repetitions [min to max]. {sum(r['errors'] for r in rows)} request errors in the paired run.\n\n")
    text += table(overhead_header("final"), overhead_rows(rows, "final", "C"))
    deletions = defaultdict(list)
    for path in sorted(folder.glob("rq3del_*.json")):
        for r in json.loads(path.read_text())["rows"]:
            deletions[r["users"], r["records"], r["mode"]].append(r)
    if deletions:
        lines = []
        for (users, records, mode), v in sorted(deletions.items(), key=lambda k: (k[0][:2], MODES.index(k[0][2]))):
            direct = " / ".join(fmt(statistics.median(t["direct_median_ms"][s] for t in v))
                                for s in ("shop", "delivery", "marketing"))
            done = f"{sum(t['completed'] for t in v)}/{sum(t['requested'] for t in v)}"
            times = [t["median_s"] for t in v if t["median_s"] is not None]
            lines.append([users, records, LABEL[mode], len(v), direct, done,
                          fmt(statistics.median(times), 2) if times else "-"])
        text += "\n### Deletion cost (paired run)\n\n" + table(
            ["users", "records", "mode", "reps", "direct delete ms (shop/delivery/marketing)", "completed",
             "end-to-end median s"], lines)
    return text


def main():
    text = "# Evaluation results (generated by harness.report; do not edit)\n\n"
    text += "\n".join(part for part in (rq1(), rq2(), rq3(), final_vs_c()) if part)
    (RESULTS / "SUMMARY.md").write_text(text, newline="\n")
    print(text)


if __name__ == "__main__":
    main()
