"""
The run limits, as a fixed profile a caller can verify.

A run is held to these limits:

    graph_versions      versions of a run's graph (version 0 and every later expansion - a
                        map's items, a loop's iteration - each a new version)    GLEITZEIT_MAX_COMMITS_PER_RUN
    loop_iterations     the highest `max_iterations` a loop may ask for          GLEITZEIT_MAX_LOOP_ITERATIONS
    map_items           the highest `max_items` a map may ask for                (fixed)
    map_items_default   a map's limit when it sets no `max_items`                (fixed)
    run_tasks           tasks in one run, those maps and loops add included     GLEITZEIT_MAX_TASKS_PER_WORKFLOW
    nesting_depth       levels of map and loop bodies inside one another         (fixed)

Each Gleitzeit process reads the variables from its own environment when it starts: the server
(which checks a definition when it is submitted) and every worker (which applies them when it adds
a map's items or a loop's iteration). No process reports its limits to another, and workers can
run elsewhere (`gleitzeit serve --workers-only`), so no single query can state the limits every
process of a deployment applies. What can be stated and checked:

- DEFAULTS: this release's limits with none of the variables set;
- OVERRIDES: the variable that changes each limit, where there is one;
- effective(): the calling process's limits, read from the code that enforces them;
- fixed_profile_problems(environ): what keeps an environment from the default profile - empty
  exactly when none of the variables is set. A server and workers started from such an
  environment apply DEFAULTS: `gleitzeit serve` starts its workers with its own environment.

A caller that needs the limits (to plan how many steps fit in one run, say) uses DEFAULTS and
checks fixed_profile_problems() on the environment it starts the deployment from. A deployment it
did not start (other workers, another host) is outside what this can establish.
"""

import os
from typing import Dict, List, Mapping, Optional

DEFAULTS: Dict[str, int] = {"graph_versions": 200, "loop_iterations": 100, "map_items": 1000,
                            "map_items_default": 100, "run_tasks": 10000, "nesting_depth": 3}
OVERRIDES: Dict[str, str] = {"graph_versions": "GLEITZEIT_MAX_COMMITS_PER_RUN",
                             "loop_iterations": "GLEITZEIT_MAX_LOOP_ITERATIONS",
                             "run_tasks": "GLEITZEIT_MAX_TASKS_PER_WORKFLOW"}


def effective() -> Dict[str, int]:
    """This process's limits, as the code that enforces them read them."""
    from .core import commits, loops, mapping
    return {"graph_versions": commits.MAX_COMMITS, "loop_iterations": loops.MAX_ITERATIONS_LIMIT,
            "map_items": mapping.MAX_ITEMS_LIMIT, "map_items_default": mapping.DEFAULT_MAX_ITEMS,
            "run_tasks": mapping.MAX_RUN_TASKS, "nesting_depth": loops.MAX_DEPTH}


def fixed_profile_problems(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    """Each variable set in `environ` (default: this process's environment) - empty when none is,
    and only then. A variable set, even to the default value, is reported: the profile is the
    environment without them, which needs no parsing to confirm."""
    env = os.environ if environ is None else environ
    return [f"{variable} is set ({env[variable]!r}): {name} may differ from {DEFAULTS[name]}"
            for name, variable in OVERRIDES.items() if variable in env]
