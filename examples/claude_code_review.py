#!/usr/bin/env python3
"""
A code review with Claude Code: one Claude Code session per file, in
parallel, allowed only to read; then a summary of all findings.

    python examples/claude_code_review.py                    # Gleitzeit's own core/
    python examples/claude_code_review.py path/to/project "*.py" --limit 5

Needs: Gleitzeit running (`gleitzeit serve`) and the Claude Code CLI
(`claude` installed and logged in). One Haiku call per file, plus one.

The files are reviewed as they were when the first task ran (a moment after
the run was submitted, on a busy worker later): that task copies them into
its output folder - kept as files of the run, by SHA-256 -
and Claude Code reads that copy (`files=`), not the project. Each review is a
task with its prompt and its findings, a failed review is retried, and a
replay reviews the same file contents even after the project has changed:
e.g. only the summary again, with another prompt, reusing the reviews.

`--tools Read,Grep,Glob` limits the tools Claude Code may use; it is no
sandbox - the worker runs `claude` as its own user, with that user's access.
Review code you do not trust on a worker set apart for it (its own machine
or VM).
"""

import argparse
import os

import gleitzeit as gz

READ_ONLY = "Read,Grep,Glob"         # Claude Code may read files - not edit them, not run commands


def claude_code(prompt, name=None, tools=READ_ONLY, files=None):
    """One Claude Code call (`claude -p`) - a shell task. With `files`, in the
    folder of those files of the run (the snapshot), else without files."""
    run_in = 'cd "$GLEITZEIT_INPUT_DIR/to_review" && ' if files else ""
    return gz.shell("sh", "-c", run_in + 'exec claude -p "$1" --model haiku --tools "$2"', "sh", prompt, tools,
                    files=files, name=name, timeout=300, retry=2)


@gz.task
def to_review(directory, pattern, limit):
    """The files to review (at most `limit`), copied into the output folder: a
    snapshot, kept as files of the run. The result: their relative paths."""
    import glob
    import os
    import shutil
    found = sorted(glob.glob(os.path.join(directory, "**", pattern), recursive=True))
    paths = [os.path.relpath(p, directory) for p in found if os.path.isfile(p)][:limit]
    for path in paths:
        os.makedirs(os.path.dirname(os.path.join(output_dir, path)), exist_ok=True)
        shutil.copyfile(os.path.join(directory, path), os.path.join(output_dir, path))
    return paths


@gz.task
def findings(paths, reviews):
    """The reviews as one text, per file - and which files have no review (it failed),
    so the summary does not read as covering them."""
    done = [f"## {path}\n{review['stdout'].strip()}" for path, review in zip(paths, reviews) if review]
    failed = [path for path, review in zip(paths, reviews) if not review]
    coverage = f"Reviewed {len(done)} of {len(paths)} files."
    if failed:
        coverage += " Not reviewed (the review failed): " + ", ".join(failed) + " - say so in the summary."
    return coverage + "\n\n" + "\n\n".join(done)


@gz.workflow
def code_review(directory, pattern="*.py", limit=4):
    """Review files with Claude Code in parallel, then summarise."""
    paths = to_review(directory, pattern, limit)
    reviews = gz.map(lambda path: claude_code(
        f"Review the file {path} for bugs and risky code. Only the files under review are in this "
        "folder - modules it imports from elsewhere are not missing. At most 3 findings, one line each "
        "with the line number, or 'No issues'. Answer with the findings only.",
        name="review", files=[paths]), paths, join="all_done", max_items=50)
    return claude_code(
        "Below are code review findings, per file. Summarise them for the team in at most 6 bullet "
        "points, most important first.\n\n" + str(findings(paths, reviews)),
        name="summary", tools="")


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="A code review with Claude Code, one session per file")
    parser.add_argument("directory", nargs="?", default=os.path.join(here, "..", "src", "gleitzeit", "core"))
    parser.add_argument("pattern", nargs="?", default="*.py")
    parser.add_argument("--limit", type=int, default=4)
    args = parser.parse_args()

    run = code_review.run(os.path.abspath(args.directory), args.pattern, args.limit, timeout=900)
    print(run.status)
    for path, review in zip(run["to_review"], run["review"]):
        print(f"\n{path}\n{review.stdout.strip() if review else '(review failed)'}")
    print("\nSummary:\n" + (run.result.stdout.strip() if run.ok else str(run.errors)))
