"""app.routers — a regular package (§17.2843).

import-linter 2.17 / grimp 3.21 (the versions CI now installs from requirements-dev.txt) do not traverse a
namespace subpackage of a regular package, so `.importlinter`'s `app.routers.assist` contract target read as
"does not exist" while this directory had no __init__.py.
"""
