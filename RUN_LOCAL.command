#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
exec "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3" server.py --port 8815
