#!/usr/bin/env python3
"""
Image classification with a local vision model: download photos, let the
model label each one, collect the labels in a table.

    python examples/image_classification.py
    python examples/image_classification.py --model qwen3.5:9b

1. Per photo (in parallel, a map): an HTTP task downloads it (`save_as` - the
   photo becomes a file of the run), the model looks at it (`images=`) and
   answers in a JSON schema (`format=` - Ollama holds the model to it: one of
   the categories, every field there), checked again on the server.
2. A summary task collects the labels and writes `labels.csv` and
   `summary.md` - files of the run too.

In the UI (http://localhost:8004) the run's Files tab shows each photo, which
model call read it (Read by: classify[i]) and the tables; the Agents tab the
model calls with their answers. A replay with another prompt reuses the
downloads.

Needs: Gleitzeit running (`gleitzeit serve`), Ollama with a model that has
vision (`ollama pull qwen3.5:4b`; `ollama show <model>` lists "vision"), and
internet access for the photos (Lorem Picsum - the same photo per id).
"""

import argparse

import gleitzeit as gz

MODEL = "qwen3.5:4b"
CATEGORIES = ["dog", "cat", "wild animal", "food", "landscape", "city", "object", "person"]

PHOTOS = [{"id": f"picsum-{n}", "url": f"https://picsum.photos/id/{n}/480/320"}
          for n in (237, 1025, 1074, 1084, 593, 0, 30, 1080, 1015, 1043)]

PROMPT = ("Classify the photo: its label (one of " + ", ".join(CATEGORIES) + "), "
          "what is in it in at most 12 words, and how sure you are (0 to 1). Answer as JSON.")
LABEL = {"type": "object",                      # the answer's shape - the model is held to it
         "properties": {"label": {"type": "string", "enum": CATEGORIES},
                        "description": {"type": "string"},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1}},
         "required": ["label", "description", "confidence"]}


def classify(photo):
    """One photo: download it, show it to the model."""
    image = gz.http(photo.url, save_as="photo.jpg", name="download",
                    headers={"User-Agent": "gleitzeit-example"})
    return gz.ollama(PROMPT, MODEL, think=False, images=[image], format=LABEL,
                     extract="json", invalid_json={"retry": 2}, name="classify")


@gz.task
def summary(photos, answers):
    """The labels as a table - returned, and written as labels.csv and summary.md."""
    import collections
    import csv
    import os
    rows = []
    for photo, answer in zip(photos, answers):
        label = (answer or {}).get("json") or {}
        rows.append({"photo": photo["id"], "label": label.get("label", "?"),
                     "confidence": label.get("confidence"), "description": label.get("description", "")})
    with open(os.path.join(output_dir, "labels.csv"), "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["photo", "label", "confidence", "description"])
        writer.writeheader()
        writer.writerows(rows)
    counts = collections.Counter(r["label"] for r in rows)
    lines = ["# Image classification", "", "| Photo | Label | Confidence | Description |", "|---|---|---|---|"]
    def cell(value):                  # a | or a line break in a model's text would break the table
        return str(value).replace("|", "\\|").replace("\n", " ")
    lines += ["| " + " | ".join(cell(r[k]) for k in ("photo", "label", "confidence", "description")) + " |"
              for r in rows]
    lines += ["", "By label: " + ", ".join(f"{k} {v}" for k, v in counts.most_common())]
    with open(os.path.join(output_dir, "summary.md"), "w") as f:
        f.write("\n".join(lines) + "\n")
    return {"labels": rows, "by_label": dict(counts)}


@gz.workflow
def image_classification(photos):
    """Each photo downloaded and labelled in parallel, then one table."""
    return summary(photos, gz.map(classify, photos))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Label photos with a local vision model")
    parser.add_argument("--model", default=MODEL, help="an Ollama model with vision")
    args = parser.parse_args()
    MODEL = args.model

    run = image_classification.run(PHOTOS, timeout=900)
    print(run.status, run.workflow_id)
    for row in (run.result or {}).get("labels", []):
        print(f"  {row['photo']:14} {row['label']:12} {row['confidence']}  {row['description']}")
    print(f"\nThe photos and tables: http://localhost:8004/workflows/{run.workflow_id}#files")
