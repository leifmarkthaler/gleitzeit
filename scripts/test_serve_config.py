"""
The configuration `gleitzeit serve` runs with in the tests - the isolated stack
(scripts/test_stack.sh) and CI (.github/workflows/ci.yml) alike.

    python scripts/test_serve_config.py <gleitzeit.yaml> <output>

The repository's configuration, with one addition: an OpenAI-compatible endpoint
`stack-hosted` on the loopback (http://127.0.0.1:11434/v1), where the tests start
a synthetic model - so hosted decisions run through serve's own workers. No key,
no real provider; the product's own defaults are unchanged.
"""

import sys

import yaml

ENDPOINT = {"stack-hosted": {"base_url": "http://127.0.0.1:11434/v1"}}


def main(source: str, target: str) -> None:
    with open(source) as f:
        config = yaml.safe_load(f)
    openai = config["handlers"]["openai"].setdefault("config", {})
    openai["endpoints"] = {**(openai.get("endpoints") or {}), **ENDPOINT}
    with open(target, "w") as f:
        yaml.safe_dump(config, f, sort_keys=False)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: test_serve_config.py <gleitzeit.yaml> <output>")
    main(sys.argv[1], sys.argv[2])
