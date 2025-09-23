#!/bin/bash
cd "/home/user/github/gleitzeit 0.0.7"
export PYTHONPATH="/home/user/github/gleitzeit 0.0.7/src:$PYTHONPATH"
python -m gleitzeit.orchestrator.component_orchestrator gleitzeit.yaml