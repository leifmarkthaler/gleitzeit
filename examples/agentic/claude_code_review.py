#!/usr/bin/env python3
"""
A code review with Claude Code: one Claude Code session per file, in
parallel, allowed only to read; then a summary of all findings.

    python examples/agentic/claude_code_review.py                    # Gleitzeit's own core/
    python examples/agentic/claude_code_review.py path/to/project "*.py" --limit 5

Needs: Gleitzeit running (`gleitzeit serve`) and the Claude Code CLI
(`claude` installed and logged in). One Haiku call per file, plus one.

Each review is a task of the run - its prompt, the file and the findings are
recorded, a failed review is retried, and the run can be replayed: e.g. only
the summary, with another prompt, reusing the reviews.
"""

import argparse
import os

import gleitzeit as gz

READ_ONLY = "Read,Grep,Glob"         # Claude Code may read files - not edit them, not run commands


def claude_code(prompt, cwd, name=None, tools=READ_ONLY):
    """One Claude Code call (`claude -p`) in a directory - a shell task."""
    return gz.shell("claude", "-p", prompt, "--model", "haiku", "--tools", tools,
                    cwd=cwd, name=name, timeout=300, retry=2)


@gz.task
def to_review(directory, pattern, limit):
    """The files to review: relative paths, at most `limit`."""
    import glob
    import os
    paths = sorted(glob.glob(os.path.join(directory, "**", pattern), recursive=True))
    return [os.path.relpath(p, directory) for p in paths if os.path.isfile(p)][:limit]


@gz.task
def findings(paths, reviews):
    """The reviews as one text, per file (a review that failed is left out)."""
    return "\n\n".join(f"## {path}\n{review['stdout'].strip()}"
                       for path, review in zip(paths, reviews) if review)


@gz.workflow
def code_review(directory, pattern="*.py", limit=4):
    """Review files with Claude Code in parallel, then summarise."""
    paths = to_review(directory, pattern, limit)
    reviews = gz.map(lambda path: claude_code(
        f"Review the file {path} for bugs and risky code. At most 3 findings, one line each "
        "with the line number, or 'No issues'. Answer with the findings only.", directory, name="review"),
        paths, join="all_done", max_items=50)
    return claude_code(
        "Below are code review findings, per file. Summarise them for the team in at most 6 bullet "
        "points, most important first.\n\n" + str(findings(paths, reviews)),
        directory, name="summary", tools="")


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="A code review with Claude Code, one session per file")
    parser.add_argument("directory", nargs="?", default=os.path.join(here, "..", "..", "src", "gleitzeit", "core"))
    parser.add_argument("pattern", nargs="?", default="*.py")
    parser.add_argument("--limit", type=int, default=4)
    args = parser.parse_args()

    run = code_review.run(os.path.abspath(args.directory), args.pattern, args.limit, timeout=900)
    print(run.status)
    for path, review in zip(run["to_review"], run["review"]):
        print(f"\n{path}\n{review.stdout.strip() if review else '(review failed)'}")
    print("\nSummary:\n" + (run.result.stdout.strip() if run.ok else str(run.errors)))
